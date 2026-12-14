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
      devShells = forAllSystems (
        pkgs:
        let
          # nixpkgs ships 1.9.1, which predates the `video` command `just video` uses.
          shot-scraper = pkgs.shot-scraper.overridePythonAttrs (old: {
            version = "1.12";
            src = pkgs.fetchFromGitHub {
              owner = "simonw";
              repo = "shot-scraper";
              tag = "1.12";
              hash = "sha256-6Ab8BsxBxPnNS1728rQ3R8lH4Al+DJnnG5Kx0zYZ7OY=";
            };
            dependencies = old.dependencies ++ [ pkgs.python3.pkgs.pydantic ];
          });
        in
        {
          default = pkgs.mkShell {
            # Keep tippecanoe in step with TIPPECANOE_VERSION in .github/workflows/deploy-site.yml
            # and Node with node-version there. uv provides Python from .python-version.
            packages = [
              pkgs.tippecanoe
              pkgs.uv
              pkgs.just
              pkgs.nodejs_22
              pkgs.ffmpeg
              shot-scraper
            ];
            # Browsers built for nixpkgs' Playwright, which shot-scraper above uses: a
            # Playwright of another version (e.g. from uvx) would look for other revisions.
            PLAYWRIGHT_BROWSERS_PATH = pkgs.playwright-driver.browsers;
            PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS = "true";
          };
        }
      );
    };
}
