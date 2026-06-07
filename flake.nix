{
  description = "CIRCT development environment for macOS (Apple Silicon)";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixpkgs-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachSystem [ "aarch64-darwin" ] (system:
      let
        pkgs = import nixpkgs { inherit system; };
        stdenv = pkgs.clangStdenv;
        llvmPkgs = pkgs.llvmPackages;
        buildCmd = pkgs.writeShellScriptBin "build" ''
          cd $HOME/workspace/circt/build/ && ninja -j8 $1 $2 $3
        '';
      in
      {
        devShells.default = pkgs.mkShell.override { inherit stdenv; } {
          nativeBuildInputs = with pkgs; [
            cmake
            ninja
            ccache 
            python3
            git
            lld
            z3
            clang-tools
            (python3.withPackages (ps: with ps; [
              psutil
              z3-solver
            ]))
          ];

          buildInputs = with pkgs; [
            libxml2
            ncurses
            zlib
            libedit
          ];

          packages = [
            buildCmd
          ];

          shellHook = ''
            export CCACHE_DIR="$PWD/.ccache"
            export PATH="$PATH:${pkgs.ccache}/bin"
            export PATH="$PATH:$PWD/build/bin"
            export PATH="$PATH:$PWD/llvm/build/bin"
          '';
        };
      }
    );
}