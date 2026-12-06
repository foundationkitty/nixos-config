{ config, pkgs, lib, ... }:

let
  sources = import ../lon.nix;

  menuDefault = "eac";

  rpmPkgs =
    if lib.versionAtLeast pkgs.rpm.version "6" then
      pkgs
    else
      pkgs.extend (_: _: {
        rpm = (import (builtins.fetchTarball https://github.com/nixos/nixpkgs/tarball/nixos-unstable) {
          config = config.nixpkgs.config;
        }).rpm;
      });

  kernel = config.system.build.eacnix.kernel;

  ublueKmods = names: pkgs.stdenvNoCC.mkDerivation {
    pname = "ublue-kmods";
    version = kernel.modDirVersion;
    dontUnpack = true;
    nativeBuildInputs = with pkgs; [ rpmPkgs.rpm cpio kmod xz ];
    installPhase = ''
      dst=$out/lib/modules/${kernel.modDirVersion}
      mkdir -p $dst
      for name in ${lib.escapeShellArgs names}; do
        rpms=(${kernel.akmods}/rpms/kmods/kmod-$name-${kernel.modDirVersion}-*.rpm)
        if [ ! -e "''${rpms[0]}" ]; then
          echo "no kmod-$name for ${kernel.modDirVersion} in Universal Blue's akmods image" >&2
          exit 1
        fi
        mkdir x-$name && (cd x-$name && rpm2cpio "''${rpms[0]}" | cpio -idm --quiet)
        found=
        for d in $(find x-$name -type d -path '*/lib/modules/${kernel.modDirVersion}'); do
          cp -a "$d/." $dst/
          found=1
        done
        [ -n "$found" ] || { echo "kmod-$name holds no modules for ${kernel.modDirVersion}" >&2; exit 1; }
      done

      for m in $(find $dst -name '*.ko*'); do
        [ "$(modinfo -F vermagic "$m" | cut -d' ' -f1)" = ${kernel.modDirVersion} ] \
          || { echo "$m isn't built for ${kernel.modDirVersion}" >&2; exit 1; }
        [ "$(modinfo -F sig_id "$m")" = "PKCS#7" ] \
          || { echo "$m isn't signed" >&2; exit 1; }
      done

      find $out -name '*.ko*' | sed -E 's/\.(xz|zst|gz)$//; s/$/.cer/' | xargs -r touch
    '';
    dontFixup = true;
    passthru.eacnix.vendorSigned = true;
  };

  esp = config.boot.loader.efi.efiSysMountPoint;
  grubCfg = "${esp}/EFI/${config.eacnix.boot.directory}/grub.cfg";
  menuEntries = pkgs.writeText "eac-grub-entries" (''
    menuentry 'Windows 11' --id windows {
      search --no-floppy --file --set=root /EFI/Microsoft/Boot/bootmgfw.efi
      chainloader /EFI/Microsoft/Boot/bootmgfw.efi
    }
  '' + {
    eac = "";
    normal = "set default=nixos-normal\n";
    windows = "set default=windows\n";
  }.${menuDefault});

  helper = ../eac-setup/EasyAntiCheat_EOS_Setup;
  haveHelper = builtins.pathExists helper;

  userCfg = config.users.users.${config.user};
  uid = toString (if userCfg.uid != null then userCfg.uid else 1000);

  easyanticheat_eos = pkgs.stdenv.mkDerivation {
    pname = "easyanticheat_eos";
    version = "0.1.7";
    src = helper;
    dontUnpack = true;
    nativeBuildInputs = [ pkgs.autoPatchelfHook ];
    buildInputs = [ pkgs.systemd pkgs.stdenv.cc.cc.lib ];
    installPhase = ''
      install -Dm755 $src $out/bin/easyanticheat_eos
    '';
  };

  epic-games-launcher =
    let
      pname = "epic-games-launcher";
      version = "0.129.0+gd00e274";

      src = pkgs.fetchurl {
        url = "https://content-download-egs.distro.on.epicgames.com/Builds/EGLv2/${lib.escapeURL version}/Linux/EpicGamesLauncher-x86_64.AppImage";
        name = "EpicGamesLauncher-${lib.replaceStrings [ "+" ] [ "-" ] version}.AppImage";
        hash = "sha256-GNbM//lMC7ZaT5/EJAAeZCNjii0IC41T+TkiknMdBYo=";
      };

      contents = pkgs.appimageTools.extract { inherit pname version src; };
    in
    pkgs.appimageTools.wrapType2 {
      inherit pname version src;

      extraPkgs = p: with p; [ curlFull zstd libxcb-cursor icu gnutls ];

      extraInstallCommands = ''
        source ${pkgs.makeWrapper}/nix-support/setup-hook
        wrapProgram $out/bin/${pname} --set PROTON_ENABLE_NVAPI 1 --set EGL_DISABLE_SELF_UPDATE 1

        for f in ${contents}/*.desktop; do
          [ -e "$f" ] || continue
          install -Dm644 "$f" "$out/share/applications/${pname}.desktop"
          sed -i 's|^Exec=[^ ]*|Exec=${pname}|' "$out/share/applications/${pname}.desktop"
        done
        if [ -d ${contents}/usr/share/icons ]; then
          mkdir -p $out/share
          cp -r ${contents}/usr/share/icons $out/share/
        fi
      '';

      meta = {
        description = "Epic Games Launcher (Linux preview)";
        homepage = "https://launcher.epicgames.com/";
        license = lib.licenses.unfree;
        platforms = [ "x86_64-linux" ];
        mainProgram = pname;
      };
    };

  epic-update = pkgs.writeShellApplication {
    name = "epic-update";
    runtimeInputs = with pkgs; [ curl gnused gnugrep openssl coreutils config.nix.package ];
    text = ''
      file=''${EPIC_NIX:-/etc/nixos/pkgs/epic.nix}
      url=$(curl -fsSL -r 0-0 -o /dev/null -w '%{url_effective}' \
        https://launcher-public-service-prod06.ol.epicgames.com/launcher/api/installer/download/EpicGamesLauncher-x86_64.AppImage)
      version=$(printf '%s' "$url" | sed -n 's|.*/Builds/EGLv2/\([^/]*\)/Linux/EpicGamesLauncher-x86_64\.AppImage.*|\1|p' | sed 's/%2[Bb]/+/g')
      if [ -z "$version" ]; then
        echo "epic-update: unexpected download URL: $url" >&2
        exit 1
      fi
      current=$(sed -n 's/^ *version = "\([^"]*+g[^"]*\)";.*/\1/p' "$file")
      if [ "$version" = "$current" ]; then
        echo "Epic Games Launcher is up to date ($current)."
        exit 0
      fi
      path=$(nix-prefetch-url --print-path --name "EpicGamesLauncher-''${version//+/-}.AppImage" "''${url%%\?*}" | tail -n 1)
      hash="sha256-$(openssl dgst -sha256 -binary "$path" | base64)"
      sed -i -e "s|version = \"$current\";|version = \"$version\";|" \
             -e "s|hash = \"sha256-[^\"]*\";|hash = \"$hash\";|" "$file"
      echo "Epic Games Launcher: $current -> $version. Run rebuild to install it."
    '';
  };
in
{
  imports = [
    ({ config, options, lib, pkgs, ... }@args:
      import "${sources.eacnix}/modules/eacnix.nix" (args // { pkgs = rpmPkgs; }))
  ];

  config = lib.mkMerge [
    {
      nixpkgs.config.nvidia.acceptLicense = true;

      eacnix = {
        enable = true;
        mode = "system";
        vendor = "bazzite";
        nvidia.enable = true;
        nvidia.flavor = "open";
        boot.generations = 1;
        boot.timeout = config.bootLoaderTimeout;
        boot.install = false;
        boot.hideFromBootMenu = false;
      };

      system.build.installBootLoader = lib.mkOverride 90 (pkgs.writeShellScript "install-lanzaboote-and-eacnix" ''
        ${config.boot.loader.external.installHook} "$@" || exit
        if ${config.system.build.eacnix.installCommand}; then
          ${pkgs.coreutils}/bin/cat ${menuEntries} >> ${lib.escapeShellArg grubCfg}
        else
          echo "warning: eacnix: the eac boot path was not updated (see above)." >&2
        fi
      '');

      hardware.xpadneo.enable = lib.mkForce false;
      boot.extraModulePackages = [ (ublueKmods [ "xpadneo" "v4l2loopback" ]) ];
      boot.kernelModules = [ "hid_xpadneo" "ntsync" ];

      services.udev.extraRules = ''
        KERNEL=="ntsync", MODE="0666"
      '';

      boot.kernelParams = [ "sysctl.kernel.kexec_load_disabled=1" ];
    }

    {
      users.users.${config.user}.packages = [ epic-games-launcher epic-update ];

      security.polkit.enable = true;
      systemd.user.services.polkit-gnome-agent = {
        description = "polkit-gnome authentication agent";
        serviceConfig = {
          ExecStart = "${pkgs.polkit_gnome}/libexec/polkit-gnome-authentication-agent-1";
          Restart = "on-failure";
        };
      };

      programs.nix-ld.enable = true;

      systemd.user.services.fortnite-rpc = {
        description = "Discord status for Fortnite";
        wantedBy = [ "default.target" ];
        serviceConfig = {
          ExecStart = "${pkgs.python3}/bin/python3 -I ${./fortnite-rpc.py}";
          Restart = "always";
          RestartSec = 10;
        };
      };
    }

    (lib.mkIf haveHelper {
      systemd.sockets.easyanticheat_eos = {
        description = "Easy Anti-Cheat (Epic Online Services)";
        wantedBy = [ "sockets.target" ];
        socketConfig.ListenSequentialPacket = "@easyanticheat_eos";
      };

      systemd.services.easyanticheat_eos = {
        description = "Easy Anti-Cheat (Epic Online Services)";
        requires = [ "easyanticheat_eos.socket" ];
        startLimitIntervalSec = 10;
        startLimitBurst = 20;
        serviceConfig = {
          ExecStart = "${easyanticheat_eos}/bin/easyanticheat_eos";
          Type = "notify";
          NotifyAccess = "main";
          NonBlocking = "yes";
          TimeoutStartSec = 10;
          Environment = [ "EAC_MODE_SERVICE=1" ];
        };
      };

      systemd.tmpfiles.rules = [
        "d /usr/local/bin 0755 root root -"
        "L+ /usr/local/bin/easyanticheat_eos - - - - ${easyanticheat_eos}/bin/easyanticheat_eos"
        "d /var/lib/easyanticheat_eos 0755 root root -"
        "d /var/lib/easyanticheat_eos/authorizedusers 0755 root root -"
        "f /var/lib/easyanticheat_eos/authorizedusers/${uid} 0644 root root -"
      ];
    })
  ];
}
