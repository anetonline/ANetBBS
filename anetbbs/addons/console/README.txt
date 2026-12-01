ANetBBS Console v1.0.0
Requires ANetBBS core v1.1.86 or later.

A full-screen sysop console for a shell on the BBS host (SSH or local).
It does not replace anetbbs-monitor or anetbbs-cfg; both still work.

Install:  Admin -> Add-ons -> ANetBBS Console -> Download & Install.
          No restart needed. Files go to DATA_DIR/addons/console.
Run:      anetbbs-console

Views (number keys or the sidebar):
  1 Dashboard   stats, 24-hour call graph, live nodes, recent log
                Enter/S spy on a node, K kick a node
  2 Callers     the last 300 logins
  3 Logs        live bbs.log with text filter (/) and level picker,
                F pauses or resumes following
  4 Services    anetbbs* systemd units; Enter shows the journal
  5 Configure   quick editors for boards, file areas, file categories,
                scheduled events and login modules; every other
                anetbbs-cfg section opens in its classic screen

T switches between the Modern and Classic (blue BBS) themes.
Ctrl+P opens the command palette, which lists every built-in theme.
The chosen theme is saved in DATA_DIR/console-settings.json.

Terminals smaller than 100x30 get a compact layout. A screen reader
works better with the line-based anetbbs-cfg and anetbbs-monitor.

Bundled libraries (in _vendor/, licences included in each
*.dist-info folder): Textual and Rich (MIT), Pygments (BSD),
markdown-it-py, mdit-py-plugins, linkify-it-py, mdurl, platformdirs
(MIT), typing_extensions (PSF).

Full guide: ANetBBS documentation -> ANetBBS Console.
