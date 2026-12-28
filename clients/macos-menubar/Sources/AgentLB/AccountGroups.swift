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
    let labels = disconnected.map {
      $0.presentation.label(now: now, activeText: nil) { _ in "" } ?? "inactive"
    }
    return Dictionary(grouping: labels) { $0 }
      .map { (label: $0.key, count: $0.value.count) }
      .sorted { $0.count != $1.count ? $0.count > $1.count : $0.label < $1.label }
      .map { "\($0.count) \($0.label)" }
      .joined(separator: " · ")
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
