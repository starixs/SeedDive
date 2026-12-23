import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

struct SeedCounter: View {
    let label: String
    @Binding var value: Int
    let range: ClosedRange<Int>
    var body: some View {
        HStack(spacing: 0) {
            Button { value -= 1 } label: { Image(systemName: "minus") }
                .disabled(value <= range.lowerBound).accessibilityLabel(tr("减少", "Decrease"))
            Rectangle().fill(P.hairline).frame(width: 1, height: 14)
            Button { value += 1 } label: { Image(systemName: "plus") }
                .disabled(value >= range.upperBound).accessibilityLabel(tr("增加", "Increase"))
        }
        .buttonStyle(SeedIconButton(size: 28)).seedSurface(radius: 8)
        .accessibilityRepresentation { Stepper(label, value: $value, in: range) }
    }
}

/// Draw only the rail and knob. NSSlider continues to handle focus, keys,
/// VoiceOver adjustments, mouse tracking and discrete vs continuous values.
struct SeedRange: NSViewRepresentable {
    @Binding var value: Double
    var ticks = 0
    @Environment(\.isEnabled) private var enabled

    final class Coordinator: NSObject {
        var value: Binding<Double>
        init(_ value: Binding<Double>) { self.value = value }
        @objc func changed(_ slider: NSSlider) { value.wrappedValue = slider.doubleValue }
    }

    func makeCoordinator() -> Coordinator { Coordinator($value) }
    func makeNSView(context: Context) -> NSSlider {
        let slider = NSSlider()
        slider.cell = SeedRangeCell()
        slider.minValue = 0
        slider.maxValue = 1
        slider.isContinuous = true
        slider.target = context.coordinator
        slider.action = #selector(Coordinator.changed(_:))
        slider.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return slider
    }
    func updateNSView(_ slider: NSSlider, context: Context) {
        context.coordinator.value = $value
        slider.isEnabled = enabled
        slider.numberOfTickMarks = ticks
        slider.allowsTickMarkValuesOnly = ticks > 1
        slider.doubleValue = value
    }
}

private final class SeedRangeCell: NSSliderCell {
    override func drawBar(inside rect: NSRect, flipped: Bool) {
        let thumb = knobRect(flipped: flipped)
        let bar = CGRect(x: rect.minX, y: thumb.midY - 2.5, width: rect.width, height: 5)
        let opacity: CGFloat = isEnabled ? 1 : 0.42
        NSColor(P.hairlineStrong).withAlphaComponent(opacity).setFill()
        NSBezierPath(roundedRect: bar, xRadius: 2.5, yRadius: 2.5).fill()
        let filled = CGRect(x: bar.minX, y: bar.minY, width: max(0, thumb.midX - bar.minX), height: bar.height)
        NSColor(P.brand).withAlphaComponent(opacity).setFill()
        NSBezierPath(roundedRect: filled, xRadius: 2.5, yRadius: 2.5).fill()
    }
    override func drawKnob(_ rect: NSRect) {
        let circle = NSBezierPath(ovalIn: CGRect(x: rect.midX - 7, y: rect.midY - 7, width: 14, height: 14))
        NSColor(P.surface).setFill()
        circle.fill()
        NSColor(isEnabled ? P.accent : P.ink3).setStroke()
        circle.lineWidth = isHighlighted ? 4 : 2.5
        circle.stroke()
    }
    override func drawTickMarks() {}
}
