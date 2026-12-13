# Kodi: Arctic Fuse 3

## What Arctic Fuse 3 can and cannot do

Read off skin.arctic.fuse.3 3.2.15's own XML and strings on a device, 2026-10-22, plus the author's
posts in the Kodi forum thread (tid 383722). Design a layout inside these limits. The author turns
down per-user micro-customisation, so a design that needs a skin change will not get one.

- **Hubs are fixed windows in a fixed order.** 1101–1104 plus Home are the customisable ones. 1105
  Search, 1106 Next Aired, 1107 Live TV and 1108 Add-ons are built-in, each switched by
  `homeswitcher.<id>.toggle` (empty = off). Hubs cannot be reordered, and each loads its rows only
  while it is the current window, so a hub with many rows costs nothing until you switch to it.
- **1106 Next Aired needs Trakt in both of its modes.** `HomeSwitcher.1106.UpNextMode` is passed
  straight to TMDbHelper as `?info=<mode>`, and its "library" mode, `library_nextaired`, is
  Trakt's `calendars/all/shows` filtered to library shows: the class sets
  `trakt_authorization = True`. Without a Trakt login the hub shows "Unauthorised 401 Error
  TraktAPI Token" (seen on a Shield, 2026-10-22). The Trakt-free equivalent is TMDbHelper's
  `library_airingnext` (library shows, next episode per show from TMDb), but it ignores the
  hub's per-day `startdate`, so it belongs in an ordinary row, not in this hub.
- **Hub mode** is `HomeSwitcher.<id>.Mode`: `Standard`, `Combined` or `Wall`. Every device here runs
  `Combined`. Only one combined row set fits per hub; a second cannot be stacked under it.
- **Spotlight is per hub**: `HomeSwitcher.<id>.Spotlight.{Path,Label,SortMethod,Limit,Target}`. Any
  widget path works; a path of `None` turns it off. It is a skin setting, not hub-layout JSON.
- **Row styles** (`widget_style`): Poster, Landscape, Square, Board, Circle, Card, Banner. Leaving
  it unset gives every row the same style.
- **The row strip cuts labels at about 15 characters** at 1080p ("Continue Watchi…"). Keep
  generated labels short, or two rows that differ only in their suffix become indistinguishable.
- **Sub-menus** are a pop-out beside the side rail. A `Custom_Submenu` group opens its rows only
  when one is picked, so a large group costs nothing to show. A `Custom_Submenu` can also be a
  *row* (Experimental): a row of tiles, each opening its list. Verified on a Shield.
- **A `Stacked_Folder` preview does not work in Combined mode.** It follows the row above it, but
  Combined shows one row at a time, each only while its own tab in the strip is selected, so the
  preview never shares the screen with its chips. Verified on a Shield 2026-10-22. It needs
  Standard mode, where rows stack vertically.
- **Icons come from three places**, all installed with the skin: `special://skin/extras/icons/`
  (about 1,800 glyphs, plus a few brands: netflix, hulu, disneyplus, apple), TMDbHelper's
  `resources/icons/themoviedb/` (only 33; there is **no** `trending.png`), and two resource packs
  read through `resource://`: `resource.images.moviegenreicons.white` (genre glyphs, `.jpg`) and
  `resource.images.studios.coloured` (~7,400 network and studio logos, lowercase names with
  spaces, e.g. `hbo max.png`). The packs are single `Textures.xbt` files, so list their names by
  reading the archive's index, not with `ls`. A missing icon renders as a blank tile and logs
  nothing.
- **No per-hub backgrounds.** Rows show about 20 items whatever the limit.
- **An empty row is hidden**, and focus jumps to the next one. A library-backed row (Embuary's
  similar/next-up) that reads as "disappears when selected" is returning nothing.

Rows can come from sources other than TMDb discover, none of which need Trakt:

- **TMDbHelper 6.18:** `trending_day`, `trending_week`, `now_playing`, `upcoming`, `airing_today`,
  `on_the_air`, `popular`, `top_rated`, `genres`, `watch_providers`, `all_networks`,
  `library_airingnext`. These are route names, so the path is `?info=<route>&tmdb_type=movie|tv`.
  A route under `items/directories/trakt/` is not automatically Trakt-only, nor safe: read its
  class for `trakt_authorization` before relying on it (`library_nextaired` lives there and needs
  a login; `library_airingnext` lives there and does not).
- **script.embuary.helper 2.0.8:** `getinprogress&type=mixed` (in-progress movies *and* episodes
  in one row), `getnextup` (next unwatched episode per show), `getnewshows` (recently added
  unwatched), `getsimilar&pos=0` (similar to the last thing watched). These read the Kodi library,
  so they inherit its dependency on the shared database.
