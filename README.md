# Places Sync

Keeps Google Maps Saved lists and a soma `places` table in step: resolves saved
URLs, plans list rebuilds, writes notes and list membership through a signed-in
Chrome over CDP, and discovers likely visits from location history and photos.

## Install

```nix
inputs.places-sync.url = "github:alexjmiller5/places-sync";
# home-manager
imports = [ inputs.places-sync.homeManagerModules.default ];
programs.places-sync.enable = true;
```

Or run once: `nix run github:alexjmiller5/places-sync -- discover pending`.

## Use

`places-sync <command> [args]`. Commands: `discover`, `listing_status`,
`maps_api`, `mklists`, `plan`, `rebuild`, `recover_been`, `resolve_place`.

Requires the `soma` CLI on PATH. Browser commands need Node and
`CDP_PORT` + `CDP_EVAL` (path to a CDP eval bridge script).
State lives in `$PLACES_SYNC_STATE`, else `$XDG_STATE_HOME/places-sync`.

## Develop

`just test`, `just check`.
