# The arm-none-eabi toolchain the firmware builds with: binutils, GCC and newlib from upstream
# sources, configured as Arch Linux's arm-none-eabi-binutils, -gcc and -newlib packages are, but
# with only the two Cortex-M33 multilibs the firmware links (t-multilib-verge), and without libcc1.
# That is GDB's plugin for compiling expressions; nothing here uses it, and it would bring the host
# compiler into the closure.
#
# nixpkgs' own cross GCC can't stand in: it is built without multilibs, nixpkgs refuses multilibs
# for cross compilers, and its compiler wrapper turns a Thumb default into an option GCC rejects.
# Both cores need the Cortex-M libraries rmprofile provides (CMakeLists.txt checks CPU 1's).
#
# Newlib goes into $out/arm-none-eabi before GCC is configured against it as its sysroot, as Arch
# lays out /usr/arm-none-eabi, so the driver finds libc_nano.a and its headers by itself.
{ lib, stdenv, fetchurl, gmp, mpfr, libmpc, isl, zlib, texinfo, perl, flex, bison }:

let
  target = "arm-none-eabi";
  binutilsVersion = "2.47";
  gccVersion = "16.2.0";
  newlibVersion = "4.6.0.20260123";
in
stdenv.mkDerivation {
  pname = "${target}-toolchain";
  version = gccVersion;

  srcs = [
    (fetchurl {
      url = "mirror://gnu/binutils/binutils-${binutilsVersion}.tar.bz2";
      sha256 = "3068128c75cda9f898ccb4211d360246e8e195ffcc9dfb655b23ae23a54800e8";
    })
    (fetchurl {
      url = "mirror://gnu/gcc/gcc-${gccVersion}/gcc-${gccVersion}.tar.xz";
      sha256 = "e6738e29597f733270731aa90600f37ffdc045079dfc27ec7e8192cc81085c3e";
    })
    (fetchurl {
      url = "https://sourceware.org/pub/newlib/newlib-${newlibVersion}.tar.gz";
      sha256 = "6ff27e3bf022666f43f7802255be680eeff722ac181b1725d21e2e8318604ee3";
    })
  ];
  sourceRoot = ".";

  nativeBuildInputs = [ texinfo perl flex bison ];
  buildInputs = [ gmp mpfr libmpc isl zlib ];

  # GCC's own build compiles the target libraries with the compiler it builds, so none of the
  # host's hardening flags reach them. Stripping is done below, as Arch does it, for the target.
  hardeningDisable = [ "format" ];
  dontStrip = true;
  enableParallelBuilding = true;

  configurePhase = "true";

  buildPhase = ''
    runHook preBuild
    src=$PWD
    jobs=''${NIX_BUILD_CORES:-1}
    export PATH=$out/bin:$PATH

    # binutils, as arm-none-eabi-binutils.
    mkdir build-binutils && cd build-binutils
    $src/binutils-${binutilsVersion}/configure --target=${target} --prefix=$out \
      --with-sysroot=$out/${target} --disable-werror --enable-multilib --enable-interwork \
      --with-gnu-as --with-gnu-ld --disable-nls --enable-ld=default --enable-plugins \
      --enable-deterministic-archives
    make -j$jobs && make install
    cd $src

    cat ${./t-multilib-verge} >> gcc-${gccVersion}/gcc/config/arm/t-multilib

    # A first GCC, C only and without a C library, to build newlib with.
    mkdir build-gcc1 && cd build-gcc1
    $src/gcc-${gccVersion}/configure --target=${target} --prefix=$src/stage1 \
      --enable-languages=c --with-newlib --without-headers --disable-shared --disable-threads \
      --disable-tls --disable-nls --disable-decimal-float --disable-libssp --disable-libgomp \
      --disable-libquadmath --disable-libffi --with-gnu-as --with-gnu-ld \
      --with-as=$out/bin/${target}-as --with-ld=$out/bin/${target}-ld \
      --with-multilib-list=rmprofile
    make -j$jobs all-gcc all-target-libgcc && make install-gcc install-target-libgcc
    cd $src

    # newlib twice, as arm-none-eabi-newlib: the full library, then the nano one renamed beside it.
    newlib() { # build directory, CFLAGS_FOR_TARGET, configure options...
      local dir=$1 cflags=$2; shift 2
      mkdir $dir && cd $dir
      PATH=$src/stage1/bin:$PATH CFLAGS_FOR_TARGET="$cflags" \
        $src/newlib-${newlibVersion}/configure --target=${target} --prefix=$out "$@"
      PATH=$src/stage1/bin:$PATH CFLAGS_FOR_TARGET="$cflags" make -j$jobs
      PATH=$src/stage1/bin:$PATH make install
      cd $src
    }
    newlib build-nano '-g -Os -ffunction-sections -fdata-sections' \
      --disable-newlib-supplied-syscalls --enable-newlib-reent-small \
      --enable-newlib-retargetable-locking --disable-newlib-fvwrite-in-streamio \
      --disable-newlib-fseek-optimization --disable-newlib-wide-orient \
      --enable-newlib-nano-malloc --disable-newlib-unbuf-stream-opt --enable-lite-exit \
      --enable-newlib-global-atexit --enable-newlib-nano-formatted-io --disable-nls
    find $out/${target}/lib -regex '.*/lib\(c\|g\|rdimon\)\.a' | while read -r a; do
      mv "$a" "''${a%.a}_nano.a"
    done
    install -d $out/${target}/include/newlib-nano
    install -m644 -t $out/${target}/include/newlib-nano $out/${target}/include/newlib.h
    newlib build-newlib '-g -O2 -ffunction-sections -fdata-sections' \
      --enable-newlib-io-long-long --enable-newlib-io-c99-formats \
      --enable-newlib-register-fini --enable-newlib-retargetable-locking \
      --disable-newlib-supplied-syscalls --disable-nls

    # The GCC the firmware builds with, as arm-none-eabi-gcc, against the newlib above.
    mkdir build-gcc && cd build-gcc
    CFLAGS_FOR_TARGET='-g -Os -ffunction-sections -fdata-sections' \
    CXXFLAGS_FOR_TARGET='-g -Os -ffunction-sections -fdata-sections' \
    $src/gcc-${gccVersion}/configure --target=${target} --prefix=$out \
      --with-sysroot=$out/${target} --with-native-system-header-dir=/include \
      --enable-languages=c,c++ --enable-plugins --disable-decimal-float --disable-libffi \
      --disable-libgomp --disable-libmudflap --disable-libquadmath --disable-libssp \
      --disable-libstdcxx-pch --disable-nls --disable-shared --disable-threads --disable-tls \
      --with-gnu-as --with-gnu-ld --with-system-zlib --with-newlib \
      --with-headers=$out/${target}/include --with-gmp --with-mpfr --with-mpc --with-isl \
      --enable-gnu-indirect-function --disable-libcc1 --with-as=$out/bin/${target}-as \
      --with-ld=$out/bin/${target}-ld --with-multilib-list=rmprofile
    make -j$jobs INHIBIT_LIBC_CFLAGS='-DUSE_TM_CLONE_REGISTRY=0'
    cd $src
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    make -C build-gcc install -j1
    # As Arch does: the target libraries lose their debug sections and notes, and the host's
    # executables and plugins are stripped. Only x86-64 ELF files are: not scripts, and not the
    # target's.
    find $out/lib/gcc/${target}/${gccVersion} $out/${target}/lib -type f \( -name '*.a' -o -name '*.o' \) \
      -exec $out/bin/${target}-objcopy -R .comment -R .note -R .debug_info -R .debug_aranges \
        -R .debug_pubnames -R .debug_pubtypes -R .debug_abbrev -R .debug_line -R .debug_str \
        -R .debug_ranges -R .debug_loc '{}' \;
    find $out/bin $out/libexec $out/${target}/bin $out/lib -type f \( -perm -0100 -o -name '*.so*' \) |
      while read -r f; do
        # ELF magic, then e_machine (offset 18) 0x3e.
        head=$(od -An -tx1 -N19 "$f" | tr -d ' \n')
        if [ "''${head:0:8}" = 7f454c46 ] && [ "''${head:36:2}" = 3e ]; then
          ''${STRIP:-strip} --strip-unneeded "$f"
        fi
      done
    rm -rf $out/share/info $out/share/man/man7
    # Where Arch puts them. release.yml ships them with the image, which links newlib-nano.
    install -Dm644 -t $out/share/licenses/${target}-newlib \
      newlib-${newlibVersion}/COPYING.NEWLIB newlib-${newlibVersion}/COPYING.LIBGLOSS
    runHook postInstall
  '';

  meta = {
    description = "arm-none-eabi binutils ${binutilsVersion}, GCC ${gccVersion} and newlib ${newlibVersion}, configured as Arch Linux's for the two Cortex-M33 multilibs Verge links";
    platforms = lib.platforms.linux;
  };
}
