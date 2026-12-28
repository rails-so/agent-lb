tell application "System Events"
  tell process "AgentLB"
    click menu bar item 1 of menu bar 2
    delay 3
    do shell script "screencapture -x out/live-1-collapsed.png"
    set found to false
    repeat with e in (entire contents of window 1)
      try
        if (description of e) starts with "Not connected" then
          click e
          set found to true
          exit repeat
        end if
      end try
    end repeat
    delay 2
    do shell script "screencapture -x out/live-2-toggled.png"
    return found
  end tell
end tell
