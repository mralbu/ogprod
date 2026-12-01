{
  description = "ogprod development shell (optional: CI does not use Nix)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "aarch64-darwin"
        "x86_64-darwin"
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          # Keep tippecanoe in step with TIPPECANOE_VERSION in .github/workflows/deploy-site.yml
          # and Node with node-version there. uv provides Python from .python-version.
          packages = [
            pkgs.tippecanoe
            pkgs.uv
            pkgs.just
            pkgs.nodejs_22
          ];
        };
      });
    };
}
