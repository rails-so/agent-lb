import Foundation

struct AccountGroups: Equatable, Sendable {
  let connected: [AccountListItem]
  let disconnected: [AccountListItem]

  init(_ items: [AccountListItem], grouped: Bool) {
    connected = grouped ? items.filter(\.isConnected) : items
    disconnected = grouped ? items.filter { !$0.isConnected } : []
  }

  func rowCount(expanded: Bool) -> Int {
    guard !disconnected.isEmpty else { return connected.count }
    return connected.count + 1 + (expanded ? disconnected.count : 0)
  }

  func disconnectedSummary(now: Date) -> String {
    var counts: [String: Int] = [:]
    for item in disconnected {
      let label = item.presentation.label(now: now, activeText: nil) { _ in "" } ?? "inactive"
      counts[label, default: 0] += 1
    }
    let ordered = counts.sorted { lhs, rhs in
      lhs.value == rhs.value ? lhs.key < rhs.key : lhs.value > rhs.value
    }
    let parts: [String] = ordered.map { entry in "\(entry.value) \(entry.key)" }
    return parts.joined(separator: " · ")
  }
}

extension AccountListItem {
  var isConnected: Bool {
    switch self {
    case .proxy(let account): account.isHeadlineCountable
    case .seat(let seat): seat.displayStatus != "reauth_required"
    }
  }

  var presentation: RowPresentation {
    switch self {
    case .proxy(let account): .forAccount(account)
    case .seat(let seat): .forSeat(seat)
    }
  }
}
