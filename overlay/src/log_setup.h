#pragma once

// A rotating file log for the overlay, alongside whatever Qt's default
// message handler already sends to stderr. On Linux, systemd's journal
// already captures that stderr output from the unit; on Windows, Task
// Scheduler captures nothing, so there would otherwise be no overlay log
// at all for the Admin app to show (docs/ADR_WINDOWS_PORT.md section 2.8:
// "each process logs to a rotating file under %LOCALAPPDATA%\deskmate\logs\").
// Installed once, at the top of main().
void installRotatingFileLog();
