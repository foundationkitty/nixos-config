{ config, pkgs, lib, ... }:

let
  cfg = config.programs.airpods;

  unstable = import (builtins.fetchTarball "https://github.com/nixos/nixpkgs/tarball/nixos-unstable")
    {
      config = config.nixpkgs.config;
    };

  librepods = (pkgs.librepods or unstable.librepods).overrideAttrs (old: {
    postPatch = (old.postPatch or "") + ''
      substituteInPlace media/mediacontroller.cpp --replace-warn \
        '{"a2dp-sink-sbc_xq", "a2dp-sink-sbc", "a2dp-sink"}' \
        '{"a2dp-sink", "a2dp-sink-sbc_xq", "a2dp-sink-sbc"}'

      substituteInPlace enums.h --replace-warn \
        '{"A3184", AirPodsModel::AirPodsMaxUSBC},' \
        '{"A3184", AirPodsModel::AirPodsMaxUSBC}, {"A3454", AirPodsModel::AirPodsMaxUSBC},'

      substituteInPlace media/mediacontroller.cpp --replace-warn \
        'return defaultSink.contains(connectedDeviceMacAddress);' \
        'return defaultSink.contains(connectedDeviceMacAddress) || (defaultSink.startsWith("alsa_output.usb-") && defaultSink.contains("AirPods"));'

      cp ${headphonesIcon} assets/airpods.png
      substituteInPlace trayiconmanager.cpp \
        --replace-warn 'QPixmap pixmap(32, 32);' 'QPixmap pixmap(64, 64);' \
        --replace-warn 'painter.setPen(Qt::white);' 'QPixmap glyph = QPixmap(":/icons/assets/airpods.png").scaled(64, 64, Qt::KeepAspectRatio, Qt::SmoothTransformation); int fillTop = 33 + 25 * (100 - qBound(0, minLevel, 100)) / 100; painter.setOpacity(0.35); painter.drawPixmap(0, 0, glyph); painter.setOpacity(1.0); painter.drawPixmap(0, 0, glyph, 0, 0, 64, 33); painter.drawPixmap(0, fillTop, glyph, 0, fillTop, 64, 64 - fillTop);' \
        --replace-warn 'painter.setFont(QFont("Arial", 12, QFont::Bold));' "" \
        --replace-warn 'painter.drawText(pixmap.rect(), Qt::AlignCenter, QString::number(minLevel) + "%");' ""
    '';
  });

  headphonesIcon = pkgs.runCommand "librepods-headphones.png"
    {
      nativeBuildInputs = [ pkgs.librsvg ];
      svg = ''
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
          <path d="M44 150 V128 A84 84 0 0 1 212 128 V150" fill="none" stroke="#fff" stroke-width="22" stroke-linecap="round"/>
          <rect x="22" y="132" width="62" height="102" rx="26" fill="#fff"/>
          <rect x="172" y="132" width="62" height="102" rx="26" fill="#fff"/>
        </svg>
      '';
      passAsFile = [ "svg" ];
    }
    ''
      rsvg-convert -w 256 -h 256 "$svgPath" -o "$out"
    '';

  waydroid-mpris = pkgs.writeShellApplication {
    name = "waydroid-mpris";
    runtimeInputs = [ pkgs.android-tools ];
    text = ''
      exec ${pkgs.python3.withPackages (ps: [ ps.dbus-fast ])}/bin/python3 -I ${./waydroid-mpris.py} "$@"
    '';
  };

  airpods-usb-default = pkgs.writeShellApplication {
    name = "airpods-usb-default";
    runtimeInputs = [ pkgs.pipewire pkgs.wireplumber pkgs.jq ];
    text = ''
      for _ in {1..40}; do
        id=$(pw-dump | jq -r '
          [ .[] | select(.type == "PipeWire:Interface:Node")
                | select((.info.props["node.name"] // "") | test("^alsa_output\\..*AirPods")) ]
          | first | .id // empty')
        if [ -n "$id" ]; then
          exec wpctl set-default "$id"
        fi
        sleep 0.25
      done
      echo "AirPods USB output never appeared in PipeWire" >&2
      exit 1
    '';
  };

  airpods-usb-capture = pkgs.writeShellApplication {
    name = "airpods-usb-capture";
    runtimeInputs = [ pkgs.usbutils pkgs.pipewire pkgs.wireplumber pkgs.bluez ];
    text = ''
      exec ${pkgs.python3}/bin/python3 -I ${./airpods-usb-capture.py} "$@"
    '';
  };
in
{
  options.programs.airpods = {
    enable = lib.mkEnableOption "AirPods Max integration (LibrePods, Digital Crown media keys)";

    waydroid = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Expose the media app running in Waydroid as an MPRIS player.";
      };

      adbAddress = lib.mkOption {
        type = lib.types.str;
        default = "192.168.240.112:5555";
        description = "Waydroid's adb address. Android Settings > About shows the IP.";
      };

      package = lib.mkOption {
        type = lib.types.str;
        default = "com.apple.android.music";
        description = "Android app to prefer when several have media sessions.";
      };
    };

    usb = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Switch to the wired output when the USB-C cable goes in, and tune it.";
      };

      latency = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = "256/48000";
        description = ''
          Audio buffer to ask for while the wired AirPods are playing (256 samples
          at 48 kHz is about 5 ms). null keeps PipeWire's default.
        '';
      };
    };
  };

  config = lib.mkIf cfg.enable {
    services.pipewire.wireplumber.extraConfig."51-airpods" = {
      "monitor.bluez.properties" = {
        "bluez5.dummy-avrcp-player" = true;
      };
    };

    services.pipewire.wireplumber.extraConfig."52-airpods-usb" = lib.mkIf cfg.usb.enable {
      "monitor.alsa.rules" = [
        {
          matches = [ { "device.name" = "~alsa_card.*AirPods.*"; } ];
          actions.update-props = {
            "api.alsa.ignore-dB" = true;
          };
       }
       {
          matches = [
            { "node.name" = "~alsa_output.*AirPods.*"; }
            { "node.name" = "~alsa_output.*"; "alsa.card_name" = "~.*AirPods.*"; }
          ];
          actions.update-props = {
            "node.description" = "AirPods Max (USB-C, lossless)";
            "priority.session" = 2500;
            "session.suspend-timeout-seconds" = 0;
          } // lib.optionalAttrs (cfg.usb.latency != null) {
            "node.latency" = cfg.usb.latency;
          };
        }
      ];
    };

    services.udev.extraRules = lib.mkIf cfg.usb.enable ''
      ACTION=="add", SUBSYSTEM=="sound", KERNEL=="card*", ATTRS{idVendor}=="05ac", ATTRS{product}=="*AirPods*", TAG+="systemd", ENV{SYSTEMD_USER_WANTS}+="airpods-usb-default.service"
      SUBSYSTEM=="hidraw", ATTRS{idVendor}=="05ac", ATTRS{product}=="*AirPods*", GROUP="input", MODE="0660"
    '';

    systemd.user.services.airpods-usb-default = lib.mkIf cfg.usb.enable {
      description = "Make the wired AirPods the default output";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe airpods-usb-default;
      };
    };

    environment.systemPackages = [
      librepods
      pkgs.playerctl
    ] ++ lib.optional cfg.usb.enable airpods-usb-capture;

    systemd.user.services.playerctld = {
      description = "Track the most recently active media player";
      wantedBy = [ "default.target" ];
      serviceConfig = {
        Type = "dbus";
        BusName = "org.mpris.MediaPlayer2.playerctld";
        ExecStart = "${pkgs.playerctl}/bin/playerctld";
        Restart = "on-failure";
      };
    };

    systemd.user.services.waydroid-mpris = lib.mkIf cfg.waydroid.enable {
      description = "Show Waydroid's media app as an MPRIS player";
      wantedBy = [ "default.target" ];
      environment = {
        WAYDROID_ADB_ADDRESS = cfg.waydroid.adbAddress;
        WAYDROID_MEDIA_PACKAGE = cfg.waydroid.package;
      };
      serviceConfig = {
        ExecStart = lib.getExe waydroid-mpris;
        Restart = "on-failure";
        RestartSec = 5;
      };
    };
  };
}
