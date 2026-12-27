{
  description = "OmenTop: bpytop-style TUI for HP OMEN/Victus fan, CPU and GPU control";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      eachSystem = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = eachSystem (
        pkgs:
        let
          omentop = pkgs.callPackage ./package.nix { };
        in
        {
          inherit omentop;
          default = omentop;
        }
      );

      overlays.default = final: prev: {
        omentop = final.callPackage ./package.nix { };
      };

      checks = eachSystem (pkgs: {
        default =
          pkgs.runCommand "omentop-smoke"
            {
              nativeBuildInputs = [ pkgs.gnugrep ];
            }
            ''
              omentop=${self.packages.${pkgs.stdenv.hostPlatform.system}.omentop}/bin/omentop
              $omentop --version | grep -q '^omentop 0.1.0$'
              $omentop --status | grep -q '^OmenTop 0.1.0'
              ! grep -q '^#!/usr/bin/env' $omentop
              touch $out
            '';
      });

      formatter = eachSystem (pkgs: pkgs.nixfmt);
    };
}
