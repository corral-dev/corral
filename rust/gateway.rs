//! High-availability native Rust Tokio gateway for `corral remote`.
//!
//! Runs in its own OS process with the Python GIL permanently released, owning:
//! - Local WebSocket listener (`ws://0.0.0.0:<port>`, `corral.v2`) with separate
//!   loopback (32) and LAN (8) channel pools
//! - HTTP `GET /healthz` on the same port
//! - Native WebSocket Ping/Pong and `FRAME_PING`/`FRAME_PONG` (<1 ms, immune to Python GIL/GC)
//! - Bounded per-channel outbound queues
//! - Unix Domain Socket bridge (`remote-bridge.sock`) and child `_worker` supervisor
//!   with heartbeat watchdog and automatic respawn without unbinding the local port.

use futures_util::{SinkExt, StreamExt};
use std::collections::HashMap;
use std::net::{IpAddr, SocketAddr};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UnixListener, UnixStream};
use tokio::process::Command;
use tokio::sync::{mpsc, watch, Mutex, RwLock};
use tokio_tungstenite::tungstenite::handshake::server::{ErrorResponse, Request, Response};
use tokio_tungstenite::tungstenite::http::StatusCode;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;

const FRAME_VERSION: u8 = 2;
const FRAME_DEVICE_OPEN: u8 = 0x01;
const FRAME_HELLO: u8 = 0x03;
const FRAME_PING: u8 = 0x04;
const FRAME_PONG: u8 = 0x05;
const FRAME_DATA: u8 = 0x10;
const CHANNEL_ID_LEN: usize = 16;
const MAX_WS_FRAME_BYTES: usize = 8 * 1024 * 1024;
const MAX_UDS_BODY_BYTES: usize = 9 * 1024 * 1024;

// UDS bridge opcodes: [u32 BE body_len][u8 op][16B channel_id][payload]
const OP_OPEN: u8 = 0x01;
const OP_CLOSE: u8 = 0x02;
const OP_FRAME: u8 = 0x03;
const OP_PING: u8 = 0x04;
const OP_PONG: u8 = 0x05;
const OP_READY: u8 = 0x06;

const MAX_LOOPBACK_CHANNELS: usize = 32;
const MAX_LAN_CHANNELS: usize = 8;
const CLIENT_OUTBOX_FRAMES: usize = 256;
const CLIENT_OUTBOX_BYTES: usize = 8 * 1024 * 1024;
const WORKER_OUTBOX_FRAMES: usize = 1024;
const WS_PING_INTERVAL: Duration = Duration::from_secs(20);
const WS_IDLE_TIMEOUT: Duration = Duration::from_secs(60);
const WORKER_WAIT_READY_TIMEOUT: Duration = Duration::from_secs(8);
const WORKER_HEARTBEAT_TIMEOUT: Duration = Duration::from_secs(30);

type ChannelId = [u8; CHANNEL_ID_LEN];

#[derive(Clone, Debug)]
pub struct GatewayConfig {
    pub listen_host: String,
    pub local_port: u16,
    pub bridge_socket: PathBuf,
    pub version: String,
    pub worker_argv: Vec<String>,
    pub worker_heartbeat_timeout_secs: u64,
}

struct ClientHandle {
    tx: mpsc::Sender<Vec<u8>>,
    queued_bytes: Arc<AtomicUsize>,
}

impl ClientHandle {
    fn try_send(&self, data: Vec<u8>) -> bool {
        let len = data.len();
        let prev = self.queued_bytes.fetch_add(len, Ordering::SeqCst);
        if prev + len > CLIENT_OUTBOX_BYTES {
            self.queued_bytes.fetch_sub(len, Ordering::SeqCst);
            return false;
        }
        match self.tx.try_send(data) {
            Ok(()) => true,
            Err(_) => {
                self.queued_bytes.fetch_sub(len, Ordering::SeqCst);
                false
            }
        }
    }
}

struct BridgeMsg {
    op: u8,
    channel_id: ChannelId,
    payload: Vec<u8>,
}

struct GatewayState {
    version: String,
    bound_port: AtomicU32,
    loopback_channels: AtomicUsize,
    lan_channels: AtomicUsize,
    worker_pid: AtomicU32,
    worker_ready: AtomicBool,
    worker_ready_tx: watch::Sender<bool>,
    worker_tx: RwLock<Option<mpsc::Sender<BridgeMsg>>>,
    clients: RwLock<HashMap<ChannelId, ClientHandle>>,
}

impl GatewayState {
    fn new(version: String) -> Self {
        let (worker_ready_tx, _) = watch::channel(false);
        Self {
            version,
            bound_port: AtomicU32::new(0),
            loopback_channels: AtomicUsize::new(0),
            lan_channels: AtomicUsize::new(0),
            worker_pid: AtomicU32::new(0),
            worker_ready: AtomicBool::new(false),
            worker_ready_tx,
            worker_tx: RwLock::new(None),
            clients: RwLock::new(HashMap::new()),
        }
    }

    fn healthz_json(&self) -> String {
        let gateway_pid = std::process::id();
        let worker_ready = self.worker_ready.load(Ordering::SeqCst);
        let worker_pid = self.worker_pid.load(Ordering::SeqCst);
        let local_port = self.bound_port.load(Ordering::SeqCst);
        let loopback = self.loopback_channels.load(Ordering::SeqCst);
        let lan = self.lan_channels.load(Ordering::SeqCst);
        // Escape version safely for JSON
        let escaped_version = self.version.replace('\\', "\\\\").replace('"', "\\\"");
        format!(
            "{{\"ok\":true,\"version\":\"{}\",\"gateway_pid\":{},\"worker_ready\":{},\"worker_pid\":{},\"local_port\":{},\"loopback_channels\":{},\"lan_channels\":{}}}",
            escaped_version, gateway_pid, worker_ready, worker_pid, local_port, loopback, lan
        )
    }

    async fn send_to_worker(&self, msg: BridgeMsg) -> bool {
        let guard = self.worker_tx.read().await;
        if let Some(tx) = guard.as_ref() {
            tx.send(msg).await.is_ok()
        } else {
            false
        }
    }

    async fn wait_for_worker_ready(&self, timeout: Duration) -> bool {
        if self.worker_ready.load(Ordering::SeqCst) {
            return true;
        }
        let mut rx = self.worker_ready_tx.subscribe();
        let deadline = tokio::time::sleep(timeout);
        tokio::pin!(deadline);
        loop {
            if *rx.borrow() {
                return true;
            }
            tokio::select! {
                changed = rx.changed() => {
                    if changed.is_err() {
                        return false;
                    }
                    if *rx.borrow() {
                        return true;
                    }
                }
                _ = &mut deadline => {
                    return self.worker_ready.load(Ordering::SeqCst);
                }
            }
        }
    }

    async fn clear_worker_and_drop_clients(&self) {
        self.worker_ready.store(false, Ordering::SeqCst);
        let _ = self.worker_ready_tx.send(false);
        {
            let mut wtx = self.worker_tx.write().await;
            *wtx = None;
        }
        // Dropping client senders closes their WebSockets cleanly so clients
        // immediately reconnect once the respawned worker is ready.
        let mut clients = self.clients.write().await;
        clients.clear();
    }
}

fn random_channel_id() -> ChannelId {
    let mut id = [0u8; CHANNEL_ID_LEN];
    let _ = getrandom::getrandom(&mut id);
    id
}

fn encode_v2_frame(frame_type: u8, channel_id: &ChannelId, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(2 + CHANNEL_ID_LEN + payload.len());
    out.push(FRAME_VERSION);
    out.push(frame_type);
    out.extend_from_slice(channel_id);
    out.extend_from_slice(payload);
    out
}

async fn write_bridge_msg<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    msg: &BridgeMsg,
) -> std::io::Result<()> {
    let body_len = 1 + CHANNEL_ID_LEN + msg.payload.len();
    let header_len = (body_len as u32).to_be_bytes();
    writer.write_all(&header_len).await?;
    writer.write_all(&[msg.op]).await?;
    writer.write_all(&msg.channel_id).await?;
    if !msg.payload.is_empty() {
        writer.write_all(&msg.payload).await?;
    }
    writer.flush().await
}

async fn read_bridge_msg<R: AsyncReadExt + Unpin>(
    reader: &mut R,
) -> std::io::Result<Option<BridgeMsg>> {
    let mut len_buf = [0u8; 4];
    match reader.read_exact(&mut len_buf).await {
        Ok(_) => {}
        Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let body_len = u32::from_be_bytes(len_buf) as usize;
    if body_len < 1 + CHANNEL_ID_LEN || body_len > MAX_UDS_BODY_BYTES {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "invalid bridge message length",
        ));
    }
    let mut body = vec![0u8; body_len];
    reader.read_exact(&mut body).await?;
    let op = body[0];
    let mut channel_id = [0u8; CHANNEL_ID_LEN];
    channel_id.copy_from_slice(&body[1..1 + CHANNEL_ID_LEN]);
    let payload = body[1 + CHANNEL_ID_LEN..].to_vec();
    Ok(Some(BridgeMsg {
        op,
        channel_id,
        payload,
    }))
}

fn is_loopback_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => v4.is_loopback(),
        IpAddr::V6(v6) => {
            v6.is_loopback() || v6.to_ipv4_mapped().is_some_and(|v4| v4.is_loopback())
        }
    }
}

async fn handle_healthz(mut stream: TcpStream, state: Arc<GatewayState>) {
    let mut buf = [0u8; 2048];
    let _ = tokio::time::timeout(Duration::from_secs(2), stream.read(&mut buf)).await;
    let body = state.healthz_json();
    let response = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        body.len(),
        body
    );
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.shutdown().await;
}

async fn handle_tcp_client(stream: TcpStream, peer: SocketAddr, state: Arc<GatewayState>) {
    let _ = stream.set_nodelay(true);
    let mut peek_buf = [0u8; 32];
    match tokio::time::timeout(Duration::from_secs(5), stream.peek(&mut peek_buf)).await {
        Ok(Ok(n)) if n >= 12 => {
            if peek_buf[..n].starts_with(b"GET /healthz") {
                handle_healthz(stream, state).await;
                return;
            }
        }
        _ => return,
    }

    let loopback = is_loopback_ip(peer.ip());
    let (counter, limit) = if loopback {
        (&state.loopback_channels, MAX_LOOPBACK_CHANNELS)
    } else {
        (&state.lan_channels, MAX_LAN_CHANNELS)
    };

    // Atomic slot admission
    loop {
        let current = counter.load(Ordering::SeqCst);
        if current >= limit {
            return;
        }
        if counter
            .compare_exchange(current, current + 1, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            break;
        }
    }

    struct SlotGuard<'a>(&'a AtomicUsize);
    impl Drop for SlotGuard<'_> {
        fn drop(&mut self) {
            self.0.fetch_sub(1, Ordering::SeqCst);
        }
    }
    let _slot_guard = SlotGuard(counter);

    let ws_config = WebSocketConfig {
        max_message_size: Some(MAX_WS_FRAME_BYTES),
        max_frame_size: Some(MAX_WS_FRAME_BYTES),
        ..Default::default()
    };

    let callback = |req: &Request, mut resp: Response| -> Result<Response, ErrorResponse> {
        // Reject browser cross-site WebSocket requests (matching LocalServer origins=[None]).
        if req.headers().contains_key("origin") {
            let mut err = ErrorResponse::new(Some("Origin not allowed".to_string()));
            *err.status_mut() = StatusCode::FORBIDDEN;
            return Err(err);
        }
        if let Some(proto) = req.headers().get("sec-websocket-protocol") {
            if let Ok(text) = proto.to_str() {
                if text.split(',').any(|p| p.trim() == "corral.v2") {
                    if let Ok(val) = "corral.v2".parse() {
                        resp.headers_mut().insert("sec-websocket-protocol", val);
                    }
                }
            }
        }
        Ok(resp)
    };

    let ws_stream = match tokio::time::timeout(
        Duration::from_secs(10),
        tokio_tungstenite::accept_hdr_async_with_config(stream, callback, Some(ws_config)),
    )
    .await
    {
        Ok(Ok(ws)) => ws,
        _ => return,
    };

    if !state.wait_for_worker_ready(WORKER_WAIT_READY_TIMEOUT).await {
        return;
    }

    let channel_id = random_channel_id();
    let (out_tx, mut out_rx) = mpsc::channel::<Vec<u8>>(CLIENT_OUTBOX_FRAMES);
    let queued_bytes = Arc::new(AtomicUsize::new(0));
    {
        let mut clients = state.clients.write().await;
        clients.insert(
            channel_id,
            ClientHandle {
                tx: out_tx.clone(),
                queued_bytes: queued_bytes.clone(),
            },
        );
    }

    let peer_ip_bytes = peer.ip().to_string().into_bytes();
    if !state
        .send_to_worker(BridgeMsg {
            op: OP_OPEN,
            channel_id,
            payload: peer_ip_bytes,
        })
        .await
    {
        state.clients.write().await.remove(&channel_id);
        return;
    }

    // Send FRAME_DEVICE_OPEN to client immediately so handshake starts with zero delay.
    let open_frame = encode_v2_frame(FRAME_DEVICE_OPEN, &channel_id, &[]);
    let (mut ws_sink, mut ws_source) = ws_stream.split();
    if ws_sink.send(Message::Binary(open_frame)).await.is_err() {
        state.clients.write().await.remove(&channel_id);
        let _ = state
            .send_to_worker(BridgeMsg {
                op: OP_CLOSE,
                channel_id,
                payload: Vec::new(),
            })
            .await;
        return;
    }

    let last_rx = Arc::new(Mutex::new(Instant::now()));
    let mut ping_interval = tokio::time::interval(WS_PING_INTERVAL);
    ping_interval.tick().await; // consume immediate first tick

    loop {
        tokio::select! {
            outbound = out_rx.recv() => {
                match outbound {
                    Some(frame) => {
                        queued_bytes.fetch_sub(frame.len(), Ordering::SeqCst);
                        if ws_sink.send(Message::Binary(frame)).await.is_err() {
                            break;
                        }
                    }
                    None => {
                        let _ = ws_sink.send(Message::Close(None)).await;
                        break;
                    }
                }
            }
            incoming = ws_source.next() => {
                match incoming {
                    Some(Ok(Message::Binary(raw))) => {
                        *last_rx.lock().await = Instant::now();
                        if raw.len() < 2 + CHANNEL_ID_LEN || raw[0] != FRAME_VERSION {
                            break;
                        }
                        let frame_type = raw[1];
                        if frame_type == FRAME_PING {
                            // Answer application-level ping directly in Rust (<1 ms, zero GIL).
                            let pong = encode_v2_frame(FRAME_PONG, &channel_id, &[]);
                            if ws_sink.send(Message::Binary(pong)).await.is_err() {
                                break;
                            }
                            continue;
                        }
                        if frame_type == FRAME_PONG {
                            continue;
                        }
                        if frame_type == FRAME_HELLO || frame_type == FRAME_DATA {
                            if !state.send_to_worker(BridgeMsg {
                                op: OP_FRAME,
                                channel_id,
                                payload: raw,
                            }).await {
                                break;
                            }
                        }
                    }
                    Some(Ok(Message::Ping(payload))) => {
                        *last_rx.lock().await = Instant::now();
                        if ws_sink.send(Message::Pong(payload)).await.is_err() {
                            break;
                        }
                    }
                    Some(Ok(Message::Pong(_))) => {
                        *last_rx.lock().await = Instant::now();
                    }
                    Some(Ok(Message::Text(_))) => {
                        *last_rx.lock().await = Instant::now();
                    }
                    Some(Ok(Message::Close(_))) | Some(Err(_)) | None => {
                        break;
                    }
                    Some(Ok(Message::Frame(_))) => {}
                }
            }
            _ = ping_interval.tick() => {
                if last_rx.lock().await.elapsed() >= WS_IDLE_TIMEOUT {
                    break;
                }
                if ws_sink.send(Message::Ping(Vec::new())).await.is_err() {
                    break;
                }
            }
        }
    }

    state.clients.write().await.remove(&channel_id);
    let _ = state
        .send_to_worker(BridgeMsg {
            op: OP_CLOSE,
            channel_id,
            payload: Vec::new(),
        })
        .await;
}

async fn handle_worker_connection(
    stream: UnixStream,
    state: Arc<GatewayState>,
    heartbeat_timeout: Duration,
    mut shutdown_rx: watch::Receiver<bool>,
) {
    let (mut reader, mut writer) = stream.into_split();
    let (tx, mut rx) = mpsc::channel::<BridgeMsg>(WORKER_OUTBOX_FRAMES);

    // Replace any previous worker connection
    state.clear_worker_and_drop_clients().await;
    {
        let mut wtx = state.worker_tx.write().await;
        *wtx = Some(tx.clone());
    }

    let writer_task = tokio::spawn(async move {
        while let Some(msg) = rx.recv().await {
            if write_bridge_msg(&mut writer, &msg).await.is_err() {
                break;
            }
        }
    });

    loop {
        let read_fut = read_bridge_msg(&mut reader);
        let msg = tokio::select! {
            res = tokio::time::timeout(heartbeat_timeout, read_fut) => {
                match res {
                    Ok(Ok(Some(m))) => m,
                    _ => break, // EOF, error, or worker heartbeat timeout
                }
            }
            _ = shutdown_rx.changed() => {
                if *shutdown_rx.borrow() {
                    break;
                }
                continue;
            }
        };

        match msg.op {
            OP_READY => {
                state.worker_ready.store(true, Ordering::SeqCst);
                let _ = state.worker_ready_tx.send(true);
            }
            OP_PING => {
                let _ = tx
                    .try_send(BridgeMsg {
                        op: OP_PONG,
                        channel_id: [0u8; CHANNEL_ID_LEN],
                        payload: Vec::new(),
                    });
            }
            OP_FRAME => {
                let clients = state.clients.read().await;
                if let Some(handle) = clients.get(&msg.channel_id) {
                    if !handle.try_send(msg.payload) {
                        drop(clients);
                        state.clients.write().await.remove(&msg.channel_id);
                        let _ = tx.try_send(BridgeMsg {
                            op: OP_CLOSE,
                            channel_id: msg.channel_id,
                            payload: Vec::new(),
                        });
                    }
                }
            }
            OP_CLOSE => {
                state.clients.write().await.remove(&msg.channel_id);
            }
            _ => {}
        }
    }

    writer_task.abort();
    state.clear_worker_and_drop_clients().await;
}

async fn supervise_worker_process(
    argv: Vec<String>,
    state: Arc<GatewayState>,
    mut shutdown_rx: watch::Receiver<bool>,
) {
    if argv.is_empty() {
        return;
    }
    let mut backoff = Duration::from_millis(500);
    let max_backoff = Duration::from_secs(10);

    loop {
        if *shutdown_rx.borrow() {
            return;
        }
        let started = Instant::now();
        let mut cmd = Command::new(&argv[0]);
        if argv.len() > 1 {
            cmd.args(&argv[1..]);
        }
        cmd.kill_on_drop(true);
        let child = match cmd.spawn() {
            Ok(c) => c,
            Err(_) => {
                tokio::select! {
                    _ = tokio::time::sleep(backoff) => {}
                    _ = shutdown_rx.changed() => { if *shutdown_rx.borrow() { return; } }
                }
                backoff = (backoff * 2).min(max_backoff);
                continue;
            }
        };

        if let Some(pid) = child.id() {
            state.worker_pid.store(pid, Ordering::SeqCst);
        }
        let mut child = child;

        tokio::select! {
            _ = child.wait() => {}
            _ = shutdown_rx.changed() => {
                if *shutdown_rx.borrow() {
                    let _ = child.kill().await;
                    let _ = child.wait().await;
                    state.worker_pid.store(0, Ordering::SeqCst);
                    return;
                }
            }
        }

        state.worker_pid.store(0, Ordering::SeqCst);
        state.clear_worker_and_drop_clients().await;

        if started.elapsed() >= Duration::from_secs(30) {
            backoff = Duration::from_millis(500);
        }
        tokio::select! {
            _ = tokio::time::sleep(backoff) => {}
            _ = shutdown_rx.changed() => { if *shutdown_rx.borrow() { return; } }
        }
        backoff = (backoff * 2).min(max_backoff);
    }
}

fn prepare_uds_listener(path: &Path) -> std::io::Result<UnixListener> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    if path.exists() {
        let _ = std::fs::remove_file(path);
    }
    let listener = UnixListener::bind(path)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
    Ok(listener)
}

pub async fn run_gateway_async(
    config: GatewayConfig,
    shutdown_rx: watch::Receiver<bool>,
) -> std::io::Result<()> {
    let state = Arc::new(GatewayState::new(config.version.clone()));
    let uds_listener = prepare_uds_listener(&config.bridge_socket)?;
    let heartbeat_timeout = if config.worker_heartbeat_timeout_secs > 0 {
        Duration::from_secs(config.worker_heartbeat_timeout_secs)
    } else {
        WORKER_HEARTBEAT_TIMEOUT
    };

    // Spawn UDS accept loop
    let uds_state = state.clone();
    let mut uds_shutdown = shutdown_rx.clone();
    let uds_task = tokio::spawn(async move {
        loop {
            tokio::select! {
                accepted = uds_listener.accept() => {
                    match accepted {
                        Ok((stream, _)) => {
                            let s = uds_state.clone();
                            let sd = uds_shutdown.clone();
                            handle_worker_connection(stream, s, heartbeat_timeout, sd).await;
                        }
                        Err(_) => {
                            tokio::time::sleep(Duration::from_millis(100)).await;
                        }
                    }
                }
                _ = uds_shutdown.changed() => {
                    if *uds_shutdown.borrow() {
                        break;
                    }
                }
            }
        }
    });

    // Spawn worker supervisor
    let sup_state = state.clone();
    let sup_shutdown = shutdown_rx.clone();
    let worker_task = tokio::spawn(supervise_worker_process(
        config.worker_argv.clone(),
        sup_state,
        sup_shutdown,
    ));

    // Bind TCP listener with retry backoff (survives transient port-in-use during restart)
    let tcp_state = state.clone();
    let mut tcp_shutdown = shutdown_rx.clone();
    let listen_addr = format!("{}:{}", config.listen_host, config.local_port);
    let tcp_task = tokio::spawn(async move {
        let mut retry = Duration::from_secs(1);
        let listener = loop {
            match TcpListener::bind(&listen_addr).await {
                Ok(l) => break l,
                Err(_) => {
                    tokio::select! {
                        _ = tokio::time::sleep(retry) => {}
                        _ = tcp_shutdown.changed() => {
                            if *tcp_shutdown.borrow() {
                                return;
                            }
                        }
                    }
                    retry = (retry * 2).min(Duration::from_secs(30));
                }
            }
        };
        if let Ok(local_addr) = listener.local_addr() {
            tcp_state
                .bound_port
                .store(local_addr.port() as u32, Ordering::SeqCst);
        }
        loop {
            tokio::select! {
                accepted = listener.accept() => {
                    if let Ok((stream, peer)) = accepted {
                        tokio::spawn(handle_tcp_client(stream, peer, tcp_state.clone()));
                    }
                }
                _ = tcp_shutdown.changed() => {
                    if *tcp_shutdown.borrow() {
                        break;
                    }
                }
            }
        }
    });

    let mut wait_shutdown = shutdown_rx.clone();
    while !*wait_shutdown.borrow() {
        if wait_shutdown.changed().await.is_err() {
            break;
        }
    }

    tcp_task.abort();
    uds_task.abort();
    let _ = worker_task.await;
    let _ = std::fs::remove_file(&config.bridge_socket);
    Ok(())
}

pub fn run_gateway_blocking(config: GatewayConfig) -> Result<(), String> {
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .thread_name("corral-gateway")
        .build()
        .map_err(|e| format!("failed to build tokio runtime: {e}"))?;

    rt.block_on(async move {
        let (shutdown_tx, shutdown_rx) = watch::channel(false);
        let sig_tx = shutdown_tx.clone();
        tokio::spawn(async move {
            #[cfg(unix)]
            {
                use tokio::signal::unix::{signal, SignalKind};
                let mut sigterm = signal(SignalKind::terminate()).ok();
                tokio::select! {
                    _ = tokio::signal::ctrl_c() => {}
                    _ = async {
                        if let Some(ref mut s) = sigterm {
                            s.recv().await;
                        } else {
                            std::future::pending::<()>().await;
                        }
                    } => {}
                }
            }
            #[cfg(not(unix))]
            {
                let _ = tokio::signal::ctrl_c().await;
            }
            let _ = sig_tx.send(true);
        });

        run_gateway_async(config, shutdown_rx)
            .await
            .map_err(|e| e.to_string())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::AsyncReadExt;

    #[test]
    fn loopback_detection_handles_v4_and_v6() {
        assert!(is_loopback_ip("127.0.0.1".parse().unwrap()));
        assert!(is_loopback_ip("::1".parse().unwrap()));
        assert!(is_loopback_ip("::ffff:127.0.0.1".parse().unwrap()));
        assert!(!is_loopback_ip("203.0.113.10".parse().unwrap()));
    }

    #[tokio::test]
    async fn healthz_responds_before_and_after_worker_ready() {
        let dir = std::env::temp_dir().join(format!("corral-gw-test-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let sock_path = dir.join("bridge.sock");

        // Reserve an ephemeral port
        let probe = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = probe.local_addr().unwrap().port();
        drop(probe);

        let (sd_tx, sd_rx) = watch::channel(false);
        let cfg = GatewayConfig {
            listen_host: "127.0.0.1".to_string(),
            local_port: port,
            bridge_socket: sock_path.clone(),
            version: "1.0.16-test".to_string(),
            worker_argv: Vec::new(),
            worker_heartbeat_timeout_secs: 10,
        };
        let gw = tokio::spawn(run_gateway_async(cfg, sd_rx));
        tokio::time::sleep(Duration::from_millis(120)).await;

        // 1. Before worker connects: /healthz returns worker_ready: false
        let mut s = TcpStream::connect(format!("127.0.0.1:{port}")).await.unwrap();
        s.write_all(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .await
            .unwrap();
        let mut resp = String::new();
        s.read_to_string(&mut resp).await.unwrap();
        assert!(resp.contains("200 OK"));
        assert!(resp.contains("\"worker_ready\":false"));

        // 2. Connect mock worker over UDS and send OP_READY
        let mut uds = UnixStream::connect(&sock_path).await.unwrap();
        write_bridge_msg(
            &mut uds,
            &BridgeMsg {
                op: OP_READY,
                channel_id: [0u8; CHANNEL_ID_LEN],
                payload: Vec::new(),
            },
        )
        .await
        .unwrap();
        tokio::time::sleep(Duration::from_millis(80)).await;

        // 3. After worker ready: /healthz returns worker_ready: true
        let mut s2 = TcpStream::connect(format!("127.0.0.1:{port}")).await.unwrap();
        s2.write_all(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .await
            .unwrap();
        let mut resp2 = String::new();
        s2.read_to_string(&mut resp2).await.unwrap();
        assert!(resp2.contains("\"worker_ready\":true"));
        assert!(resp2.contains("\"version\":\"1.0.16-test\""));

        let _ = sd_tx.send(true);
        let _ = gw.await;
        let _ = std::fs::remove_dir_all(&dir);
    }
}
