{ config, lib, pkgs, ... }:

let
  cfg = config.programs.places-sync;
in {
  options.programs.places-sync = {
    enable = lib.mkEnableOption "places-sync";
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ./package.nix { };
      description = "places-sync package to install.";
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ cfg.package ];
  };
}
