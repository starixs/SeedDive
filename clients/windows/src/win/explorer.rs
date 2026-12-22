//! Proof for ordinary local Explorer directories. Never enumerate the disk,
//! follow a junction, or forward the address bar's absolute path.
use super::probe;
use crate::uia::{UiaElement, control};
use std::collections::hash_map::RandomState;
use std::hash::BuildHasher;
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use windows::Win32::Storage::FileSystem::GetDriveTypeW;
use windows::core::HSTRING;

fn local_dir(path: &Path) -> bool {
    path.symlink_metadata()
        .is_ok_and(|m| m.is_dir() && m.file_attributes() & 0x400 == 0)
}

fn directory(name: &str) -> Option<PathBuf> {
    let start = name.find(":\\")?.checked_sub(1)?;
    let s = name.get(start..)?;
    if !s.as_bytes()[0].is_ascii_alphabetic()
        || s[2..].contains([':', '/'])
        || s[3..].split('\\').any(|v| matches!(v, "." | ".."))
    {
        return None;
    }
    // SAFETY: a local drive root, NUL terminated for this call.
    if unsafe { GetDriveTypeW(&HSTRING::from(&s[..3])) } != 3 {
        return None;
    }
    let path = PathBuf::from(s);
    let mut cursor = PathBuf::new();
    for part in path.components() {
        cursor.push(part);
        if cursor.is_absolute() && !local_dir(&cursor) {
            return None;
        }
    }
    Some(path)
}

fn token(path: &Path) -> String {
    static KEY: OnceLock<RandomState> = OnceLock::new();
    format!("{:016x}", KEY.get_or_init(RandomState::new).hash_one(path))
}

fn address(e: &UiaElement, pid: u32, found: &mut Vec<(usize, PathBuf)>) {
    if e.process_id != pid || e.is_password {
        return;
    }
    if e.class_name == "ToolbarWindow32"
        && e.automation_id == "1001"
        && e.rect[2] > 0
        && e.rect[3] > 0
        && let Some(dir) = directory(&e.name)
    {
        found.push((e.handle, dir));
    }
    for c in &e.children {
        address(c, pid, found);
    }
}

fn mark(e: &mut UiaElement, pid: u32, bar: usize, dir: &Path, budget: &mut usize) {
    if e.process_id != pid || e.is_password {
        return;
    }
    if e.handle == bar {
        e.name = dir.file_name().unwrap_or_default().to_string_lossy().into_owned();
        e.help_text.clear();
        e.control_type = control::TEXT;
        e.automation_id = format!("explorer-dir-{}", token(dir));
    } else if e.control_type == control::LIST_ITEM
        && e.class_name == "UIItem"
        && e.rect[2] > 0
        && e.rect[3] > 0
        && *budget > 0
        && !e.name.contains(['\\', '/', ':', '\0'])
        && !matches!(e.name.as_str(), "" | "." | "..")
    {
        *budget -= 1;
        let path = dir.join(&e.name);
        if local_dir(&path) {
            e.automation_id = format!("explorer-child-{}", token(&path));
        }
    }
    for c in &mut e.children {
        mark(c, pid, bar, dir, budget);
    }
}

pub(super) fn annotate(root: &mut UiaElement, pid: u32) -> bool {
    if root.class_name != "CabinetWClass" {
        return false;
    }
    let Some(system) = std::env::var_os("SystemRoot") else {
        return false;
    };
    let shell = PathBuf::from(system).join("explorer.exe");
    if !probe::image_path(pid).is_some_and(|p| p.eq_ignore_ascii_case(&shell.to_string_lossy())) {
        return false;
    }
    let mut found = Vec::new();
    address(root, pid, &mut found);
    let [(bar, dir)] = found.as_slice() else {
        return false;
    };
    let mut budget = 150;
    mark(root, pid, *bar, dir, &mut budget);
    true
}
