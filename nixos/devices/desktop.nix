{ config, pkgs, lib, ... }:

let

    sources = import ./lon.nix;
    lanzaboote = import sources.lanzaboote { };

    unstable = import (builtins.fetchTarball https://github.com/nixos/nixpkgs/tarball/nixos-unstable)
    {
      config = config.nixpkgs.config;
    };

    nvidiaVersionsMatch = pkgs.writeShellScript "nvidia-versions-match" ''
      v=$(${pkgs.gnugrep}/bin/grep -oE -m1 '[0-9]+\.[0-9]+(\.[0-9]+)?' /proc/driver/nvidia/version 2>/dev/null | ${pkgs.coreutils}/bin/head -n1)
      if [ -n "$v" ] && [ -e "/run/opengl-driver/lib/libnvidia-ml.so.$v" ]; then
        exit 0
      fi
      echo "NVIDIA kernel module (''${v:-not loaded}) doesn't match userspace libs; skipping until reboot" >&2
      exit 1
    '';

    lr2oraja = (unstable.callPackage "${sources.lr2oraja-endlessdream-nix}/pkgs/lr2oraja-endlessdream" {
      libjportaudio = unstable.callPackage "${sources.lr2oraja-endlessdream-nix}/pkgs/libjportaudio" { };
    }).overrideAttrs {
      lr2oraja-endlessdream-version = "0.4.0";
      postFixup = ''
        wrapProgram $out/bin/lr2oraja-endlessdream \
          --prefix LD_LIBRARY_PATH : "${lib.makeLibraryPath (with unstable; [
            stdenv.cc.cc.lib pipewire libpulseaudio alsa-lib
          ])}"
      '';
    };

in

{

  imports = [
    ./pkgs/waydroid-nv.nix
    ./pkgs/xvsr.nix
    ./pkgs/epic.nix
    lanzaboote.nixosModules.lanzaboote
  ];

  # Bootloader

  boot.loader.systemd-boot.enable = lib.mkForce false;
  boot.loader.efi.canTouchEfiVariables = true;
  boot.loader.timeout = 0;

  boot.lanzaboote = {
    enable = true;
    pkiBundle = "/var/lib/sbctl";
  };

  boot.kernelModules = [ "sg" "v4l2loopback" ];
  boot.extraModprobeConfig = ''
    options v4l2loopback devices=1 video_nr=10 card_label="Vive Cam" exclusive_caps=1
  '';

  boot.lanzaboote.configurationLimit = 5;

  boot.kernelParams = [
    "usbcore.old_scheme_first=1"
    "nvidia.NVreg_EnableResizableBar=1"
  ];

  boot.consoleLogLevel = 3;

  hardware.rasdaemon.enable = true;

  environment.shellAliases.rebuild = "sudo nixos-rebuild switch";

  # Secondary storage

  boot.supportedFilesystems = [ "ntfs" ];
  systemd.tmpfiles.rules = [
    "d /etc/bitlocker 0700 root root -"
  ];

  environment.etc.crypttab.text = ''
    storage      UUID=${config.storageuuid}    /etc/bitlocker/storage.key  bitlk,nofail
    crucial      UUID=${config.crucialuuid}    /root/secret.key  luks,nofail
  '';

  fileSystems."/mnt/storage" = {
    device = "/dev/mapper/storage";
    fsType = "ntfs3";
    options = [
      "rw"
      "uid=1000"
      "gid=100"
      "umask=007"
      "nofail"
      "force"
    ];
  };

  fileSystems."/mnt/crucial" = {
    device = "/dev/mapper/crucial";
    fsType = "ext4";
    options = [
      "nofail"
    ];
  };

  # Graphics

  hardware.graphics.enable = true;
  services.xserver.videoDrivers = ["nvidia"];

  hardware.nvidia = {
    modesetting.enable = true;
    nvidiaPersistenced = true;
    powerManagement.enable = true;
    powerManagement.finegrained = false;
    open = true;
    nvidiaSettings = true;
    package = config.boot.kernelPackages.nvidiaPackages.stable;

  };

  systemd.services.gpu-undervolt = {
    description = "Apply GPU undervolt";
    wantedBy = [ "multi-user.target" "suspend.target" ];
    after = [ "suspend.target" "nvidia-resume.service" ];
    serviceConfig = {
      Type = "oneshot";
      ExecCondition = nvidiaVersionsMatch;
      ExecStart = "${pkgs.python3.withPackages (ps: [ ps.nvidia-ml-py ])}/bin/python3 /home/${config.user}/.config/scripts/uv.py 1815 150";
      Environment = "LD_LIBRARY_PATH=/run/opengl-driver/lib";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };

  systemd.services.nvidia-persistenced.serviceConfig.ExecCondition = nvidiaVersionsMatch;
  systemd.services.nvidia-container-toolkit-cdi-generator.serviceConfig.ExecCondition = nvidiaVersionsMatch;

  hardware.enableAllFirmware = true;
  hardware.firmware = with pkgs; [ linux-firmware ];

  powerManagement.cpuFreqGovernor = "performance";

  # Use Manually Specified Location

  location.provider = "manual";
  location.latitude = config.lat;
  location.longitude = config.long;

  # WM

  services.gnome.gnome-keyring.enable = true;

  programs.sway = {
    package = unstable.sway;
    enable = true;
    wrapperFeatures.gtk = true;
  };

  services.greetd = {
    enable = true;
    settings = rec {
      initial_session = {
        command = "sway --unsupported-gpu";
        user = "${config.user}";
      };
      default_session = initial_session;
    };
  };

  security.pam.services = {
    login.u2fAuth = true;
    sudo.u2fAuth = true;
    swaylock.u2fAuth = true;
    swaylock.rules.auth.unix.order = config.security.pam.services.swaylock.rules.auth.u2f.order + 10;
  };

  # Ports

  networking.firewall = {
    allowedTCPPorts = [ 11434 8000 8080 ];
  };

  # Docker

  virtualisation.docker.enable = true;
  virtualisation.docker.daemon.settings.features.cdi = true;
  hardware.nvidia-container-toolkit.enable = true;

  # Vive Cam

  systemd.user.services.vive-cam = {
    description = "Vive camera";
    serviceConfig = {
      ExecStart = "${pkgs.ffmpeg}/bin/ffmpeg -hide_banner -loglevel error -f v4l2 -input_format yuyv422 -i /dev/v4l/by-id/usb-Alpha_Imaging_Tech_HTC_Vive-video-index0 -vf scale=640:480 -pix_fmt yuv420p -f v4l2 /dev/video10";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };

  # Appimage Libs

  programs.appimage.package = pkgs.appimage-run.override { extraPkgs = pkgs: [
    pkgs.curlFull
    pkgs.zstd
    pkgs.libxcb-cursor
    pkgs.icu
    pkgs.gnutls
  ]; };

  services.flatpak.enable = true;

  programs.xvsr = {
    enable = true;
    output = "DP-2";
    lsfgPackage = pkgs.callPackage (unstable.path + "/pkgs/by-name/ls/lsfg-vk/package.nix") { };
  };

  networking.firewall.trustedInterfaces = [ "eno1" ];

  services.jackett.enable = true;
  services.jackett.package = unstable.jackett;

  services.openssh.enable = true;

  programs.obs-studio = {
    enable = true;
    plugins = with pkgs.obs-studio-plugins; [ obs-pipewire-audio-capture ];
    package = pkgs.symlinkJoin {
      name = "obs-studio";
      paths = [ pkgs.obs-studio ];
      nativeBuildInputs = [ pkgs.makeWrapper ];
      postBuild = ''
       wrapProgram $out/bin/obs --set __NV_DISABLE_EXPLICIT_SYNC 1
      '';
    };
  };

  users.users.${config.user}.packages = with pkgs; [
    brightnessctl
    chromium
    (pkgs.callPackage ./pkgs/greenlight.nix {
      flags = [
        "--ozone-platform=x11"
      ];
    })
    i3status
    lr2oraja
    lxappearance
    unstable.makemkv
    unstable.umu-launcher
    v4l-utils
    wofi
 ];

}
