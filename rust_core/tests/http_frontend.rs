use std::{
    fs,
    io::{Read, Write},
    net::{TcpListener, TcpStream},
    sync::Arc,
    time::Duration,
};
use web3_quant_core::{
    engine::HftExecutionEngine,
    server::{AuthManager, DashboardServer},
};

fn connection(server: Arc<DashboardServer>) -> (TcpStream, std::thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
    client
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    let thread = std::thread::spawn(move || {
        server
            .handle_connection(listener.accept().unwrap().0)
            .unwrap()
    });
    (client, thread)
}
fn request(server: &Arc<DashboardServer>, request: &str) -> String {
    let (mut client, thread) = connection(server.clone());
    client.write_all(request.as_bytes()).unwrap();
    let mut response = String::new();
    client.read_to_string(&mut response).unwrap();
    thread.join().unwrap();
    response
}

#[test]
fn actual_frontend_login_status_metrics_and_websocket() {
    let root = std::env::temp_dir().join(format!("native-http-audit-{}", std::process::id()));
    fs::create_dir_all(&root).unwrap();
    let mirror = root.join("mirror.json");
    let engine = Arc::new(HftExecutionEngine::new_with_mirror(
        root.join("portfolio.json"),
        mirror,
    ));
    let frontend = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../frontend");
    let mut server = DashboardServer::new(engine, &frontend);
    fs::write(
        root.join("credentials"),
        "USERNAME=audit\nPASSWORD=offline-test-password\n",
    )
    .unwrap();
    server.auth = Arc::new(AuthManager::new(root.join("credentials")));
    let server = Arc::new(server);
    let bad = request(
        &server,
        "GET /api/v5/status HTTP/1.1\r\nHost: localhost\r\n\r\n",
    );
    assert!(bad.starts_with("HTTP/1.1 401"));
    let body = r#"{"username":"audit","password":"offline-test-password"}"#;
    let response = request(
        &server,
        &format!(
            "POST /api/login HTTP/1.1\r\nHost: localhost\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        ),
    );
    assert!(response.starts_with("HTTP/1.1 200"));
    let cookie = response
        .lines()
        .find_map(|line| line.strip_prefix("Set-Cookie: "))
        .unwrap()
        .split(';')
        .next()
        .unwrap()
        .to_string();
    for name in [
        "app.js",
        "chart.js",
        "feed.js",
        "html.js",
        "legs.js",
        "live.js",
        "positions.js",
        "scanner.js",
        "ticker.js",
        "trades.js",
        "types.js",
    ] {
        let response = request(
            &server,
            &format!("GET /dist/{name} HTTP/1.1\r\nHost: localhost\r\n\r\n"),
        );
        assert!(response.starts_with("HTTP/1.1 200"));
        assert!(response.contains("Content-Type: application/javascript; charset=utf-8\r\n"));
        let body = response.split_once("\r\n\r\n").unwrap().1;
        assert_eq!(
            body,
            fs::read_to_string(frontend.join("dist").join(name)).unwrap()
        );
        if name == "app.js" {
            assert!(body.contains("from './chart.js'"));
        }
    }
    for path in ["/", "/login"] {
        let response = request(
            &server,
            &format!("GET {path} HTTP/1.1\r\nHost: localhost\r\nCookie: {cookie}\r\n\r\n"),
        );
        assert!(response.contains("text/html; charset=utf-8"));
        assert!(response.contains("src=\"./dist/app.js\""));
    }
    let response = request(
        &server,
        &format!("GET /api/v5/status HTTP/1.1\r\nHost: localhost\r\nCookie: {cookie}\r\n\r\n"),
    );
    let value: serde_json::Value =
        serde_json::from_str(response.split_once("\r\n\r\n").unwrap().1).unwrap();
    assert_eq!(value["mode"], "PAPER");
    assert_eq!(value["trading_equity_usd"], 10000.0);
    assert_eq!(value["trading_net_pnl_usd"], 0.0);
    let response = request(
        &server,
        &format!(
            "GET /api/v5/live_readiness HTTP/1.1\r\nHost: localhost\r\nCookie: {cookie}\r\n\r\n"
        ),
    );
    assert!(response.starts_with("HTTP/1.1 200"));
    let readiness: serde_json::Value =
        serde_json::from_str(response.split_once("\r\n\r\n").unwrap().1).unwrap();
    assert_eq!(readiness["active_mode"], "PAPER");
    assert_eq!(value["hl_live_execution"], readiness);
    // An independent RFC 6455 client validates the server handshake and push framing.
    use tungstenite::client::IntoClientRequest;
    let (client, thread) = connection(server.clone());
    let mut req = "ws://localhost/ws".into_client_request().unwrap();
    req.headers_mut().insert("Cookie", cookie.parse().unwrap());
    let (mut ws, response) = tungstenite::client(req, client).unwrap();
    assert_eq!(response.status(), 101);
    let push: serde_json::Value =
        serde_json::from_str(ws.read().unwrap().to_text().unwrap()).unwrap();
    assert_eq!(push["total_equity_usd"], value["total_equity_usd"]);
    assert_eq!(push["trading_equity_usd"], value["trading_equity_usd"]);
    assert_eq!(push["trading_net_pnl_usd"], value["trading_net_pnl_usd"]);
    assert_eq!(push["hl_live_execution"], readiness);
    ws.send(tungstenite::Message::Ping(b"audit".to_vec()))
        .unwrap();
    loop {
        if let tungstenite::Message::Pong(bytes) = ws.read().unwrap() {
            assert_eq!(bytes, b"audit");
            break;
        }
    }
    ws.close(None).unwrap();
    assert!(matches!(ws.read().unwrap(), tungstenite::Message::Close(_)));
    thread.join().unwrap();
    let metrics = request(
        &server,
        &format!("GET /metrics HTTP/1.1\r\nHost: localhost\r\nCookie: {cookie}\r\n\r\n"),
    );
    assert!(metrics.contains("q5_rust_tick_processing_ns"));
    assert!(metrics.contains("q5_io_uring_flush_ns"));
    for path in ["/dist/../Cargo.toml", "/dist/missing.js"] {
        assert!(request(
            &server,
            &format!("GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n")
        )
        .starts_with("HTTP/1.1 404"));
    }
    let bad = r#"{"username":"audit","password":"wrong"}"#;
    assert!(request(
        &server,
        &format!(
            "POST /api/login HTTP/1.1\r\nContent-Length: {}\r\n\r\n{bad}",
            bad.len()
        )
    )
    .starts_with("HTTP/1.1 401"));
    fs::remove_dir_all(root).unwrap();
}
