//! Keep monitor pixels and their grid together. Local change detection can
//! accumulate drift, but wire ratios always compare adjacent emitted grids.

use std::sync::Arc;
use std::time::Instant;

use freefall_client_core::tile_diff::{
    CpuTileDiffer, DEFAULT_LUMA_THRESHOLD, DEFAULT_RGB_THRESHOLD, TILE_GRID_TILES, TileDiffSummary,
    compute_cpu_tile_diff,
};

use crate::frame::{self, Bgra};

#[derive(Clone)]
pub(crate) struct CachedFrame {
    pub(crate) image: Bgra,
    pub(crate) captured_at: Option<Instant>,
    grid: Option<Arc<TileDiffSummary>>,
}

impl CachedFrame {
    pub(crate) fn new(image: Bgra, captured_at: Option<Instant>, grid: Option<TileDiffSummary>) -> Self {
        Self {
            image,
            captured_at,
            grid: grid.map(Arc::new),
        }
    }

    pub(crate) fn monitor_view(
        &mut self,
        origin: [f64; 2],
        region: [f64; 4],
        cpu: Option<&mut CpuTileDiffer>,
    ) -> Result<(Bgra, Arc<TileDiffSummary>), String> {
        let image = frame::crop(&self.image, origin, region)?;
        // Reducing an already-polled CPU image must not stage a new local
        // baseline. Only an exact full view can reuse the texture's grid.
        let full = (image.width, image.height) == (self.image.width, self.image.height);
        let grid = if let Some(cpu) = cpu {
            cpu.evaluate(&image.data, image.width, image.height, &[], None)
        } else if full && let Some(grid) = &self.grid {
            return Ok((image, Arc::clone(grid)));
        } else {
            compute_cpu_tile_diff(&image.data, image.width, image.height, &[], None, None, None, None)
        };
        let grid = Arc::new(grid);
        if full {
            self.grid = Some(Arc::clone(&grid));
        }
        Ok((image, grid))
    }
}

#[derive(Default)]
pub(crate) struct SentTiles {
    previous: Option<Arc<TileDiffSummary>>,
    pending: Option<Arc<TileDiffSummary>>,
}

impl SentTiles {
    pub(crate) fn stage(&mut self, grid: Arc<TileDiffSummary>) {
        self.pending = Some(grid);
    }

    pub(crate) fn summary(&self) -> Option<TileDiffSummary> {
        let grid = self.pending.as_ref()?;
        if self.previous.as_ref().is_some_and(|prev| Arc::ptr_eq(prev, grid)) {
            return Some(grid.as_unchanged());
        }
        let mut out = (**grid).clone();
        if let Some(prev) = &self.previous {
            let rgb = grid
                .rgb
                .chunks_exact(3)
                .zip(prev.rgb.chunks_exact(3))
                .filter(|(a, b)| (0..3).any(|c| a[c].abs_diff(b[c]) >= DEFAULT_RGB_THRESHOLD))
                .count();
            let luma = grid
                .luma
                .iter()
                .zip(&prev.luma)
                .filter(|(a, b)| a.abs_diff(**b) >= DEFAULT_LUMA_THRESHOLD)
                .count();
            out.rgb_change_ratio = rgb as f64 / TILE_GRID_TILES as f64;
            out.luma_change_ratio = luma as f64 / TILE_GRID_TILES as f64;
            // Local drift baseline may still match an earlier frame while adjacent
            // emitted grids clearly differ (e.g. 140 -> 151 -> 131). Preserve the
            // change signal so downstream never treats an empty local diff as static.
            if (rgb > 0 || luma > 0) && out.diff_tiles.is_empty() && !out.diff_tile_overflow {
                out.changed = true;
                out.diff_tile_overflow = true;
            }
        } else {
            out.rgb_change_ratio = 1.0;
            out.luma_change_ratio = 1.0;
            if out.diff_tiles.is_empty() {
                out.diff_tile_overflow = true;
            }
        }
        Some(out)
    }

    pub(crate) fn commit(&mut self) {
        if let Some(grid) = self.pending.take() {
            self.previous = Some(grid);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn flat(value: u8) -> Bgra {
        let mut image = Bgra::black(64, 64);
        for px in image.data.chunks_exact_mut(4) {
            px[..3].fill(value);
        }
        image
    }

    fn sample(cpu: &mut CpuTileDiffer, image: &Bgra) -> TileDiffSummary {
        cpu.evaluate(&image.data, image.width, image.height, &[], None)
    }

    fn stage(sent: &mut SentTiles, grid: Arc<TileDiffSummary>) -> TileDiffSummary {
        sent.stage(grid);
        sent.summary().unwrap()
    }

    #[test]
    fn cpu_sample_followed_by_an_empty_poll_keeps_the_new_pixels_and_grid_together() {
        let mut cpu = CpuTileDiffer::new();
        let mut sent = SentTiles::default();
        for value in [20, 217] {
            // A local poll has already replaced the WGC image before grab.
            let mut cached = CachedFrame::new(flat(value), None, None);
            let region = [0.0, 0.0, 64.0, 64.0];
            let local = (value == 20).then_some(&mut cpu);
            let (image, grid) = cached.monitor_view([0.0, 0.0], region, local).unwrap();
            assert_eq!(image, flat(value));
            assert_eq!(cached.captured_at, None);
            assert_eq!(grid.rgb, vec![value; 3072]);
            assert_eq!(stage(&mut sent, grid.clone()).rgb_change_ratio, 1.0);
            sent.commit();
            cpu.commit();

            let (_, repeat) = cached.monitor_view([0.0, 0.0], region, None).unwrap();
            assert!(Arc::ptr_eq(&grid, &repeat));
            let heartbeat = stage(&mut sent, repeat);
            assert_eq!((heartbeat.rgb_change_ratio, heartbeat.changed_rect), (0.0, None));
            sent.commit();
        }
    }

    #[test]
    fn full_monitor_gpu_grid_cannot_describe_even_a_one_pixel_crop() {
        let mut image = flat(0);
        for row in image.data.chunks_exact_mut(64 * 4) {
            row[..3].fill(255);
        }
        let gpu = sample(&mut CpuTileDiffer::new(), &image);
        let mut cached = CachedFrame::new(image, None, Some(gpu));
        let full = [0.0, 0.0, 64.0, 64.0];
        let (_, first) = cached.monitor_view([0.0, 0.0], full, None).unwrap();
        assert!(first.rgb[0] > 0);
        let (crop, reduced) = cached.monitor_view([0.0, 0.0], [1.0, 0.0, 63.0, 64.0], None).unwrap();
        assert_eq!(crop, Bgra::black(63, 64));
        assert_eq!(reduced.rgb, vec![0; 3072]);
        let (_, last) = cached.monitor_view([0.0, 0.0], full, None).unwrap();
        assert!(Arc::ptr_eq(&first, &last));
    }

    #[test]
    fn wire_ratios_follow_adjacent_emissions_without_rebasing_local_drift() {
        for (values, expected) in [([100, 107, 113], 0.0), ([140, 151, 131], 1.0)] {
            let mut cpu = CpuTileDiffer::new();
            let mut sent = SentTiles::default();
            for value in &values[..2] {
                stage(&mut sent, Arc::new(sample(&mut cpu, &flat(*value))));
                cpu.commit();
                sent.commit();
            }
            let local = sample(&mut cpu, &flat(values[2]));
            assert_eq!(local.rgb_change_ratio, 1.0 - expected);
            let wire = stage(&mut sent, Arc::new(local));
            assert_eq!((wire.rgb_change_ratio, wire.luma_change_ratio), (expected, expected));
            if expected > 0.0 {
                assert!(wire.changed);
                assert!(wire.diff_tile_overflow || !wire.diff_tiles.is_empty());
            }
        }
    }

    #[test]
    fn failed_delivery_and_backend_switch_preserve_the_last_sent_grid() {
        let mut sent = SentTiles::default();
        let grid = |value| Arc::new(sample(&mut CpuTileDiffer::new(), &flat(value)));
        stage(&mut sent, grid(70));
        sent.commit();
        // A fresh grab or GPU fallback supersedes an uncommitted send.
        stage(&mut sent, grid(220));
        let wire = stage(&mut sent, grid(71));
        assert_eq!(wire.rgb_change_ratio, 0.0);
        sent.commit();
        sent.commit();
        let mut red = flat(71);
        for px in red.data.chunks_exact_mut(4) {
            px[2] += 12;
        }
        let rgb = Arc::new(sample(&mut CpuTileDiffer::new(), &red));
        sent.stage(rgb);
        let wire = sent.summary().unwrap();
        assert_eq!((wire.rgb_change_ratio, wire.luma_change_ratio), (1.0, 0.0));
        sent = SentTiles::default();
        assert!(sent.summary().is_none());
        assert_eq!(stage(&mut sent, grid(71)).rgb_change_ratio, 1.0);
    }
}
