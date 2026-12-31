import SwiftUI

struct DisconnectedRow: View {
  let count: Int
  let summary: String
  let height: Double
  @Binding var expanded: Bool
  @State private var isHovered = false

  var body: some View {
    Button {
      withAnimation(.easeOut(duration: 0.15)) { expanded.toggle() }
    } label: {
      HStack(spacing: 8) {
        Image(systemName: "chevron.right")
          .font(.system(size: 8, weight: .semibold))
          .rotationEffect(.degrees(expanded ? 90 : 0))
          .frame(width: 16, height: 16)
        Text("Not connected")
          .font(.system(size: 12))
        Text("\(count)")
          .font(.system(size: 12))
          .monospacedDigit()
          .foregroundStyle(.tertiary)
        Spacer(minLength: 4)
        if !expanded {
          Text(summary)
            .font(.system(size: 10, design: .monospaced))
            .lineLimit(1)
            .truncationMode(.tail)
        }
      }
      .foregroundStyle(.secondary)
      .modifier(RowSurface(height: height, dimmed: false, hovered: isHovered))
    }
    .buttonStyle(.plain)
    .onHover { isHovered = $0 }
    .help("Show or hide accounts that need a new sign-in or have no subscription")
    .accessibilityLabel("Not connected, \(count) accounts, \(summary)")
    .accessibilityValue(expanded ? "Expanded" : "Collapsed")
  }
}
