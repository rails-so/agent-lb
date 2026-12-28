set out to ""
tell application "System Events"
  tell process "AgentLB"
    click menu bar item 1 of menu bar 2
    delay 7
    set {wx, wy} to position of window 1
    set {ww, wh} to size of window 1
    set rowY to wy + wh - 54
    set out to out & "before " & wh
    click at {wx + 80, rowY}
    delay 2
    do shell script "screencapture -x out/live-2-open.png"
    set {ww, wh} to size of window 1
    set out to out & " opened " & wh
    click at {wx + 80, rowY}
    delay 2
    do shell script "screencapture -x out/live-3-closed-again.png"
    set {ww, wh} to size of window 1
    set out to out & " closed " & wh
  end tell
end tell
return out
