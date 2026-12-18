{ lib, python313, writeShellApplication }:

# One entry point: `places-sync <command> [args]` runs scripts/<command>.py.
writeShellApplication {
  name = "places-sync";
  text = ''
    cmds="discover listing_status maps_api mklists plan rebuild recover_been resolve_place"
    if [ $# -eq 0 ] || [ "$1" = --help ] || [ "$1" = -h ]; then
      echo "usage: places-sync <command> [args]   commands: $cmds" >&2
      echo "each command has its own --help or usage line" >&2
      exit 2
    fi
    cmd="''${1//-/_}"; shift
    case " $cmds " in *" $cmd "*) ;; *) echo "places-sync: unknown command $cmd; one of: $cmds" >&2; exit 2;; esac
    exec ${lib.getExe python313} -B ${./scripts}/"$cmd".py "$@"
  '';
  meta = {
    description = "Sync Google Maps Saved places with a soma places table";
    license = lib.licenses.mit;
    platforms = lib.platforms.unix;
    mainProgram = "places-sync";
  };
}
