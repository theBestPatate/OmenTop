{
  lib,
  stdenvNoCC,
  python3,
}:

stdenvNoCC.mkDerivation {
  pname = "omentop";
  version = "0.1.0";

  src = lib.fileset.toSource {
    root = ./.;
    fileset = ./omentop.py;
  };

  # Only needed so patchShebangs can point the script at this python3.
  nativeBuildInputs = [ python3 ];

  dontConfigure = true;
  dontBuild = true;

  installPhase = ''
    runHook preInstall
    install -Dm755 omentop.py $out/bin/omentop
    patchShebangs $out/bin/omentop
    runHook postInstall
  '';

  meta = {
    description = "bpytop-style terminal monitor and control for HP OMEN/Victus laptops";
    homepage = "https://github.com/theBestPatate/OmenTop";
    mainProgram = "omentop";
    platforms = lib.platforms.linux;
  };
}
