//! A first-run question can outlast the brain's WebSocket keepalive deadline.
use std::net::{TcpListener, TcpStream};
use std::sync::mpsc;
use std::time::Duration;

use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
use freefall_client_core::protocol::{encode, ev};
use freefall_client_core::runner::{RunHooks, parse_args, run_with};
use serde_json::json;
use tungstenite::{Message, WebSocket};

const LIMIT: Duration = Duration::from_secs(3);

fn run(
    answer: &'static str,
    brain: impl FnOnce(WebSocket<TcpStream>, mpsc::Sender<()>) + Send + 'static,
) -> (Result<Vec<String>, String>, u32) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
    let args = parse_args(&["--brain".into(), url, "--text".into(), "hello".into()]).unwrap();
    let (ready, prompt) = mpsc::channel();
    let (finish, wait) = mpsc::channel();
    let peer = std::thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(LIMIT)).unwrap();
        let mut ws = tungstenite::accept(stream).unwrap();
        assert!(ws.read().unwrap().to_text().unwrap().contains(ev::SESSION_CREATE));
        let created = json!({"session":"s", "brain":"fixture"});
        ws.send(Message::text(encode(ev::SESSION_CREATED, Some("s"), 0., 1, &created)))
            .unwrap();
        prompt.recv_timeout(LIMIT).unwrap();
        brain(ws, finish);
    });
    let (backends, handles) = fakes::backends(None);
    let grabs = handles.grabs.clone();
    let mut hooks = RunHooks::fake();
    hooks.consent = Some(Gate::new(
        None,
        false,
        Box::new(move |_| {
            ready.send(()).unwrap();
            // Only answer after the peer has observed the expected control frames.
            wait.recv_timeout(2 * LIMIT).unwrap();
            assert_eq!(*grabs.borrow(), 0);
            Some(answer.into())
        }),
    ));
    let result = run_with("fixture", &args, backends, hooks);
    peer.join().unwrap();
    (result, *handles.grabs.borrow())
}

fn finish_task(ws: &mut WebSocket<TcpStream>) {
    let mut frame = false;
    loop {
        match ws.read().unwrap() {
            Message::Binary(_) => frame = true,
            Message::Text(t) if t.contains(ev::INPUT_TEXT_APPEND) => break,
            Message::Text(_) => {}
            other => panic!("unexpected {other:?}"),
        }
    }
    assert!(frame);
    let done = json!({"task_id":"t", "state":"done", "title":"hello"});
    ws.send(Message::text(encode(ev::TASK_UPDATED, Some("s"), 1., 4, &done)))
        .unwrap();
}

#[test]
fn immediate_acceptance_still_sends_the_task() {
    let (result, _) = run("yes", |mut ws, answer| {
        answer.send(()).unwrap();
        finish_task(&mut ws);
    });
    result.unwrap();
}

#[test]
fn pongs_during_consent_but_only_shares_after_acceptance() {
    let (result, _) = run("yes", |mut ws, answer| {
        // A normal brain sends a label immediately after session.created.
        for (i, (kind, data)) in [
            (ev::LABEL_UPDATED, json!({"label":"Listening"})),
            (ev::SAY, json!({"text":"queued"})),
        ]
        .into_iter()
        .enumerate()
        {
            ws.send(Message::text(encode(kind, Some("s"), 0., i as u64 + 2, &data)))
                .unwrap();
            let payload = tungstenite::Bytes::from(vec![i as u8]);
            ws.send(Message::Ping(payload.clone())).unwrap();
            assert_eq!(ws.read().expect("pong before consent"), Message::Pong(payload));
        }
        answer.send(()).unwrap();
        finish_task(&mut ws);
    });
    assert!(result.unwrap().iter().any(|line| line == "say: queued"));
}

#[test]
fn declining_sends_no_request_or_frame() {
    let (result, grabs) = run("n", |mut ws, answer| {
        // Dispatching a command here would send a result before the pong.
        let command = json!({"cmds":[{"cmd_id":"c1", "line":"press a", "mode":"drive"}]});
        ws.send(Message::text(encode(ev::COMMANDS, Some("s"), 0., 2, &command)))
            .unwrap();
        ws.send(Message::Ping(Default::default())).unwrap();
        assert_eq!(ws.read().unwrap(), Message::Pong(Default::default()));
        answer.send(()).unwrap();
        assert!(matches!(ws.read(), Err(_) | Ok(Message::Close(_))));
    });
    assert_eq!(result.unwrap_err(), "no screen sent: you did not accept");
    assert_eq!(grabs, 0);
}

#[test]
fn a_closed_session_cannot_start_capture_after_a_yes() {
    use tungstenite::protocol::{CloseFrame, frame::coding::CloseCode};

    let (result, grabs) = run("yes", |mut ws, answer| {
        ws.close(Some(CloseFrame {
            code: CloseCode::Normal,
            reason: "fixture stopped".into(),
        }))
        .unwrap();
        answer.send(()).unwrap();
        assert!(matches!(ws.read(), Err(_) | Ok(Message::Close(_))));
    });
    assert_eq!(result.unwrap_err(), "brain closed the session: fixture stopped");
    assert_eq!(grabs, 0);
}
