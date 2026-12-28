set found to false
tell application "System Events"
  tell process "AgentLB"
    click menu bar item 1 of menu bar 2
    delay 7
    do shell script "screencapture -x out/live-1-collapsed.png"
    set target to missing value
    repeat with e in (entire contents of window 1)
      try
        set d to description of e
        if d starts with "Not connected" then
          log d & " | " & (value of attribute "AXValue" of e as text)
          set target to contents of e
          exit repeat
        end if
      end try
    end repeat
    if target is not missing value then
      set found to true
      click target
      delay 2
      do shell script "screencapture -x out/live-2-open.png"
      click target
      delay 2
      do shell script "screencapture -x out/live-3-closed-again.png"
    end if
  end tell
end tell
return found
