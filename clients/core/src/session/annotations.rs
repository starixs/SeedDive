//! Command-stream annotations use the same grammar and frame bounds as the brain.
use super::*;
use freefall_lines::{Elements, Parsed, draw, parse_line};

impl<T: Transport> Client<T> {
    pub fn dismiss_latest(&mut self) -> Result<(), String> {
        if let Some(ids) = self.b.overlay.as_mut().and_then(|o| o.dismiss_latest()) {
            self.send(ev::DRAW_EVENT, &json!({"kind":"dismissed","by":"user","ids":ids}))?;
        }
        Ok(())
    }

    pub fn dismiss_ink(&mut self) -> Result<(), String> {
        if let Some(overlay) = self.b.overlay.as_mut().filter(|o| o.supports_draw()) {
            overlay.clear();
            self.send(ev::DRAW_EVENT, &json!({"kind":"cleared","by":"user","ids":[]}))?;
        }
        Ok(())
    }

    pub(super) fn annotation(&mut self, c: &WireCommand, original: String) -> Result<Value, String> {
        if !self.b.overlay.as_ref().is_some_and(|o| o.supports_draw())
            || c.confirm_token.is_some()
            || c.open_folder.is_some()
            || c.single_window.is_some()
            || c.line.len() > 32768
        {
            return Err(original);
        }
        safety::check_mode(
            self.cfg.mode,
            c.mode,
            self.binding().is_some() || self.b.input.screen_background(),
        )?;
        if c.line.trim() == "clear" && c.element.is_none() {
            self.b.overlay.as_mut().unwrap().clear();
            return Ok(json!({"via":"overlay"}));
        }
        let seq = c.frame_seq.or(c.seq).ok_or_else(|| original.clone())?;
        let Some((_, mapping)) = self.frames.iter().find(|(s, _)| *s == seq) else {
            return Err("no_frame_mapping".into());
        };
        let mapping = *mapping;
        if c.seq.is_some_and(|s| s != seq) || self.frames.back().is_none_or(|(_, m)| m.region != mapping.region) {
            return Err("stale_target".into());
        }
        self.b.capture.verify_display()?;
        let table = if let Some(reference) = &c.element {
            let sent = self
                .tables
                .iter()
                .find(|t| t.name == reference.table && t.size == mapping.frame)
                .ok_or("stale_target")?;
            let el = sent
                .rows
                .iter()
                .find(|e| e.n == Some(reference.n))
                .ok_or("stale_target")?;
            let target = self.binding().ok_or("no_target_app")?;
            let tree = self.b.ax.tree(target, mapping.region, mapping.frame)?;
            let (now, _) = privacy::element_table(&tree, target, mapping.frame);
            if !now.contains(el) {
                return Err("stale_target".into());
            }
            let rect = json!({"x":el.x,"y":el.y,"w":el.w,"h":el.h});
            Some(Elements {
                table: json!(sent.name),
                items: [(reference.n as i64, rect)].into(),
            })
        } else {
            None
        };
        let [w, h] = mapping.frame.map(i64::from);
        let Some(Parsed::Command(cmd)) = parse_line(&c.line, Some(w), Some(h), 0, table.as_ref(), true) else {
            return Err(original);
        };
        if cmd.verb.starts_with("el_") != table.is_some() {
            return Err(original);
        }
        let overlay = self.b.overlay.as_mut().unwrap();
        if cmd.verb == "copy" {
            if c.readonly_mode == Some(true) {
                self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                return Err("readonly_mode".into());
            }
            let mut rect = [0u32; 4];
            for (slot, k) in rect.iter_mut().zip(["x", "y", "w", "h"]) {
                *slot = cmd.args[k]
                    .as_u64()
                    .and_then(|v| v.try_into().ok())
                    .ok_or("bad_command: invalid crop")?;
            }
            let [x, y, width, height] = rect;
            if x.checked_add(width).is_none_or(|n| n > mapping.frame[0])
                || y.checked_add(height).is_none_or(|n| n > mapping.frame[1])
            {
                return Err("bad_command: crop outside shared frame".into());
            }
            let mut args = Value::Object(cmd.args);
            overlay.check_area("box", &args, mapping)?;
            self.b.capture.copy_region(seq, rect)?;
            args["color"] = json!("green");
            let highlighted = overlay.annotate("box", args, mapping).is_ok();
            return Ok(json!({"via":"clipboard","copied":"picture","highlighted":highlighted}));
        }
        if !draw::is_any_draw_verb(&cmd.verb) {
            return Err(original);
        }
        overlay.annotate(draw::base_verb(&cmd.verb), Value::Object(cmd.args), mapping)?;
        Ok(json!({"via":"overlay"}))
    }
}
