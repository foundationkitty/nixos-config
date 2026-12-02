{ config, pkgs, lib, ... }:

let
  cfg = config.services.waydroid-gps;

  waydroid-gps = pkgs.writeShellApplication {
    name = "waydroid-gps";
    runtimeInputs = [ config.virtualisation.lxc.package ];
    text = ''
      exec ${pkgs.python3}/bin/python3 -I ${./waydroid-gps.py} "$@"
    '';
  };
in
{
  options.services.waydroid-gps = {
    enable = lib.mkEnableOption "feeding gpsd's position to Android apps in Waydroid";

    interval = lib.mkOption {
      type = lib.types.float;
      default = 0.5;
      description = "Fewest seconds between two locations sent to Android.";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.waydroid-gps = {
      description = "Feed gpsd's position to Waydroid";
      after = [ "gpsd.service" "waydroid-container.service" ];
      wants = [ "gpsd.service" ];
      wantedBy = [ "multi-user.target" ];
      environment = {
        GPSD_PORT = toString config.services.gpsd.port;
        WAYDROID_GPS_INTERVAL = toString cfg.interval;
      };
      serviceConfig = {
        ExecStart = lib.getExe waydroid-gps;
        Restart = "always";
        RestartSec = 5;
        KillMode = "mixed";
      };
    };
  };
}
