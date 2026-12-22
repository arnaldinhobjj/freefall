//! The WebSocket to the brain, and an in-memory pair for tests.
//!
//! The skeleton speaks plain `ws://` to a brain on this machine only
//! (127.0.0.1, ::1 or localhost). A remote brain over `wss://` is a later,
//! opt-in step.

use std::io::ErrorKind;
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::time::Duration;

use tungstenite::{Message, WebSocket};

use crate::protocol::SESSION_PATH;

#[derive(Debug, Clone, PartialEq)]
pub enum Incoming {
    Text(String),
    Binary(Vec<u8>),
    Closed,
}

pub trait Transport {
    fn send_text(&mut self, text: String) -> Result<(), String>;
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String>;
    /// None when nothing arrived within `timeout`.
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String>;
}

/// Parse `ws://HOST:PORT/v1/session` and refuse anything that is not loopback.
/// `localhost` may have several addresses.
pub fn loopback_addrs(url: &str) -> Result<Vec<SocketAddr>, String> {
    let rest = url.strip_prefix("ws://").ok_or("only ws:// to a local brain is supported")?;
    let (authority, path) = rest.split_once('/').map(|(a, p)| (a, format!("/{p}"))).unwrap_or((rest, String::new()));
    if path != SESSION_PATH {
        return Err(format!("brain URL must end in {SESSION_PATH}"));
    }
    if authority.contains('@') {
        return Err("no credentials in the brain URL".into());
    }
    let addrs: Vec<SocketAddr> = authority.to_socket_addrs().map_err(|e| format!("bad brain address: {e}"))?.collect();
    if addrs.is_empty() {
        return Err("bad brain address".into());
    }
    if !addrs.iter().all(|a| a.ip().is_loopback()) {
        return Err("the brain must be on this machine (loopback)".into());
    }
    Ok(addrs)
}

/// `localhost` is often ::1 first, while the brain listens on 127.0.0.1 only.
fn connect_any(addrs: &[SocketAddr], timeout: Duration) -> Result<TcpStream, String> {
    let mut why = String::new();
    for addr in addrs {
        match TcpStream::connect_timeout(addr, timeout) {
            Ok(stream) => return Ok(stream),
            Err(e) => why = format!("cannot reach the brain: {e}"),
        }
    }
    Err(why)
}

pub struct WsTransport {
    ws: WebSocket<TcpStream>,
}

impl WsTransport {
    pub fn connect(url: &str, timeout: Duration) -> Result<Self, String> {
        let stream = connect_any(&loopback_addrs(url)?, timeout)?;
        stream.set_nodelay(true).ok();
        stream.set_read_timeout(Some(timeout)).map_err(|e| e.to_string())?;
        // A brain that stopped reading must not block the client (and its stop keys) for good.
        stream.set_write_timeout(Some(timeout)).map_err(|e| e.to_string())?;
        let (ws, _resp) = tungstenite::client::client(url, stream).map_err(|e| format!("handshake failed: {e}"))?;
        Ok(WsTransport { ws })
    }
}

impl Transport for WsTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.ws.send(Message::text(text)).map_err(|e| e.to_string())
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.ws.send(Message::binary(bytes)).map_err(|e| e.to_string())
    }
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
        self.ws.get_mut().set_read_timeout(Some(timeout.max(Duration::from_millis(1)))).map_err(|e| e.to_string())?;
        loop {
            return match self.ws.read() {
                Ok(Message::Text(t)) => Ok(Some(Incoming::Text(t.as_str().to_string()))),
                Ok(Message::Binary(b)) => Ok(Some(Incoming::Binary(b.to_vec()))),
                Ok(Message::Close(_)) => Ok(Some(Incoming::Closed)),
                Ok(_) => continue, // ping/pong: tungstenite answers on the next write
                Err(tungstenite::Error::Io(e)) if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => Ok(None),
                Err(tungstenite::Error::ConnectionClosed | tungstenite::Error::AlreadyClosed) => Ok(Some(Incoming::Closed)),
                Err(e) => Err(e.to_string()),
            };
        }
    }
}

/// One end of an in-memory connection.
pub struct MemTransport {
    tx: Sender<Incoming>,
    rx: Receiver<Incoming>,
}

/// (client end, brain end).
pub fn mem_pair() -> (MemTransport, MemTransport) {
    let (a_tx, a_rx) = channel();
    let (b_tx, b_rx) = channel();
    (MemTransport { tx: a_tx, rx: b_rx }, MemTransport { tx: b_tx, rx: a_rx })
}

impl Transport for MemTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.tx.send(Incoming::Text(text)).map_err(|_| "peer gone".into())
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.tx.send(Incoming::Binary(bytes)).map_err(|_| "peer gone".into())
    }
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
        match self.rx.recv_timeout(timeout) {
            Ok(m) => Ok(Some(m)),
            Err(RecvTimeoutError::Timeout) => Ok(None),
            Err(RecvTimeoutError::Disconnected) => Ok(Some(Incoming::Closed)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_loopback_brains() {
        assert!(loopback_addrs("ws://127.0.0.1:8765/v1/session").is_ok());
        assert!(loopback_addrs("ws://[::1]:8765/v1/session").is_ok());
        assert!(loopback_addrs("ws://10.0.0.2:8765/v1/session").is_err());
        assert!(loopback_addrs("ws://8.8.8.8:80/v1/session").is_err());
        assert!(loopback_addrs("wss://127.0.0.1:8765/v1/session").is_err());
        assert!(loopback_addrs("ws://127.0.0.1:8765/other").is_err());
        let with_credentials = format!("ws://user{}127.0.0.1:8765/v1/session", '@');
        assert!(loopback_addrs(&with_credentials).is_err());
    }

    #[test]
    fn tries_every_address_of_localhost() {
        let live = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = live.local_addr().unwrap().port();
        let addrs = [SocketAddr::from(([0, 0, 0, 0, 0, 0, 0, 1], port)), live.local_addr().unwrap()];
        assert!(connect_any(&addrs, Duration::from_secs(1)).is_ok());
        assert!(connect_any(&addrs[..1], Duration::from_secs(1)).is_err());
    }

    #[test]
    fn a_brain_that_stops_reading_does_not_hang_the_client() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}{SESSION_PATH}", listener.local_addr().unwrap());
        let brain = std::thread::spawn(move || tungstenite::accept(listener.accept().unwrap().0).unwrap());
        let mut t = WsTransport::connect(&url, Duration::from_millis(300)).unwrap();
        let _never_reads = brain.join().unwrap();
        let (tx, rx) = channel();
        std::thread::spawn(move || {
            let failed = (0..200).any(|_| t.send_binary(vec![0; 1 << 20]).is_err());
            tx.send(failed).ok();
        });
        assert_eq!(rx.recv_timeout(Duration::from_secs(10)), Ok(true));
    }
}
