"""How the disk image's window looks, for dmgbuild; run by desktop/build-mac.sh."""

import os
import sys

here = os.path.abspath("desktop")
sys.path.insert(0, os.path.join(here, "art"))

from make_dmg_background import APP_ICON, APPLICATIONS_ICON, WINDOW  # noqa: E402

app = defines["app"]  # noqa: F821 (dmgbuild provides it)
app_name = os.path.basename(app)

format = "UDZO"
files = [app]
symlinks = {"Applications": "/Applications"}
icon = os.path.join(here, "icon.icns")

# dmgbuild finds the @2x version beside it.
background = os.path.join(here, "dmg-background.png")
TITLE_BAR = 32
window_rect = ((200, 160), (WINDOW[0], WINDOW[1] + TITLE_BAR))
default_view = "icon-view"
show_toolbar = show_sidebar = show_status_bar = show_pathbar = show_tab_view = False
icon_size = 128
text_size = 13
icon_locations = {app_name: APP_ICON, "Applications": APPLICATIONS_ICON}
