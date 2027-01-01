{
  description = "Verge firmware: the toolchains its build, gate and release use";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      llvm = pkgs.llvmPackages_latest;
    in {
      packages.${system} = {
        arm-none-eabi = pkgs.callPackage ./nix/arm-none-eabi.nix { };
        default = self.packages.${system}.arm-none-eabi;
      };

      devShells.${system}.default = pkgs.mkShell {
        packages = [
          self.packages.${system}.arm-none-eabi
          # Wrapped, as the host checks need it: it finds the host's C library and the sanitizers.
          llvm.clang
          llvm.lld
          # llvm-size, llvm-objcopy and llvm-objdump, which the clang images' build asks for.
          llvm.llvm
          pkgs.qemu
          pkgs.cmake
          pkgs.ninja
          # Turns the image for Verge's own probe design into a UF2.
          pkgs.picotool
          pkgs.git
          pkgs.python3
          pkgs.uv
        ];

        # The firmware's clang, unwrapped: the wrapper's host flags would change the image.
        # CMakeLists.txt and tools/gen_host.py take it from here.
        VERGE_CROSS_CLANG = "${llvm.clang-unwrapped}/bin/clang";

        # src/rp2350/CMakeLists.txt builds on it.
        PICO_SDK_PATH = "${pkgs.pico-sdk}/lib/pico-sdk";

        # uv runs the checks on this Python rather than downloading one.
        UV_PYTHON = "${pkgs.python3}/bin/python3";
        UV_PYTHON_DOWNLOADS = "never";
      };
    };
}
