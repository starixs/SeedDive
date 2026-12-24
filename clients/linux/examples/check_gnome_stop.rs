//! Manual GNOME 46 shortcut check. Starts neither screen sharing nor input.
#[cfg(target_os = "linux")]
fn main() -> Result<(), String> {
    use freefall_linux::gnome_stop::{End, listen};
    use std::{sync::mpsc, time::Duration};

    let (tx, rx) = mpsc::channel();
    let _binding = listen(move |end| {
        let _ = tx.send(end);
    })?;
    println!("Ready. Press Ctrl+Super+Escape within 15 seconds.");
    match rx.recv_timeout(Duration::from_secs(15)) {
        Ok(End::Pressed) => {
            println!("Stop received.");
            Ok(())
        }
        Err(mpsc::RecvTimeoutError::Timeout) => Err("No key press received".into()),
        _ => Err("Lost the GNOME stop shortcut".into()),
    }
}

#[cfg(not(target_os = "linux"))]
fn main() {}
