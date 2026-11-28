{
  description = "tools - Declarative configuration manager";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixpkgs-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
    }:
    let
      inherit (nixpkgs) lib;
      programNames = builtins.attrNames (
        lib.filterAttrs (
          name: type: type == "directory" && builtins.pathExists (./packages + "/${name}/default.nix")
        ) (builtins.readDir ./packages)
      );
    in
    {
      # Programs under packages/, built against the consumer's nixpkgs.
      overlays.default =
        _final: prev: lib.genAttrs programNames (name: prev.callPackage (./packages + "/${name}") { });
    }
    // flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs {
          inherit system;
          overlays = [ self.overlays.default ];
        };

        cleanPythonSource = import ./packages/cleanPythonSource.nix { inherit lib; };

        pyprojectToml = builtins.fromTOML (builtins.readFile ./pyproject.toml);

        programs = lib.filterAttrs (_: lib.meta.availableOn pkgs.stdenv.hostPlatform) (
          lib.genAttrs programNames (name: pkgs.${name})
        );

        # PEP 508 requirement -> python3Packages attr: name before any
        # extras/version/marker, lowercased, with `_` and `.` as `-`.
        pythonPackages =
          ps:
          map (
            requirement:
            let
              name = lib.toLower (
                lib.replaceStrings [ "_" "." ] [ "-" "-" ] (
                  builtins.head (builtins.match "[[:space:]]*([A-Za-z0-9._-]+).*" requirement)
                )
              );
            in
            ps.${name}
              or (throw "pyproject.toml dependency '${requirement}' has no python3Packages.${name} in nixpkgs")
          ) pyprojectToml.project.dependencies;

        # Only the Python package: packages/ edits must not rebuild tools.
        sourceWith =
          extra:
          lib.fileset.toSource {
            root = ./.;
            fileset = lib.fileset.unions (
              [
                ./pyproject.toml
                ./README.md
                ./tools
              ]
              ++ extra
            );
          };

        toolsPackage = pkgs.python3Packages.buildPythonApplication {
          pname = "tools";
          # Read from pyproject.toml so `just bump` has one place to edit.
          inherit (pyprojectToml.project) version;
          pyproject = true;

          src = sourceWith [ ];

          build-system = with pkgs.python3Packages; [
            poetry-core
          ];

          dependencies = pythonPackages pkgs.python3Packages;

          # Tests run in `checks`, not here: this derivation is rebuilt on
          # every nix-config switch and must not pay for them.
          doCheck = false;

          meta = with pkgs.lib; {
            description = "Declarative configuration manager";
            homepage = "https://github.com/ivankovnatsky/tools";
            license = licenses.mit;
            mainProgram = "tools";
          };
        };
      in
      {
        packages = programs // {
          tools = toolsPackage;
          default = toolsPackage;
        };

        # Without the program builds, flake check only evaluates them.
        checks = programs // {
          default = toolsPackage.overridePythonAttrs (_: {
            src = sourceWith [ ./tests ];
            doCheck = true;
            nativeCheckInputs = [ pkgs.git ];
            checkPhase = ''
              runHook preCheck
              python -m unittest discover -s tests -v
              runHook postCheck
            '';
          });

          settingsctl-tests =
            pkgs.runCommand "settingsctl-tests"
              {
                nativeBuildInputs = [ (pkgs.python3.withPackages (ps: [ ps.click ])) ];
                src = cleanPythonSource ./packages/settingsctl;
              }
              ''
                cp -r "$src" settingsctl
                chmod -R u+w settingsctl
                cd settingsctl
                python -m unittest discover -s tests -v
                touch "$out"
              '';

          arr-mgmt-tests =
            pkgs.runCommand "arr-mgmt-tests"
              {
                nativeBuildInputs = [
                  (pkgs.python3.withPackages (ps: [
                    ps.click
                    ps.requests
                  ]))
                ];
                src = cleanPythonSource ./packages/arr-mgmt;
              }
              ''
                cp -r "$src" arr-mgmt
                chmod -R u+w arr-mgmt
                cd arr-mgmt
                python -m unittest discover -s tests -v
                touch "$out"
              '';

          # treefmt and the devShell use pkgs.ruff; uv uses the dev group pin.
          ruff-pin =
            let
              pinned = lib.findFirst (lib.hasPrefix "ruff==") null pyprojectToml.dependency-groups.dev;
              expected = "ruff==${pkgs.ruff.version}";
            in
            assert lib.assertMsg (
              pinned == expected
            ) "pyproject.toml dev group must pin ${expected} to match nixpkgs, found ${toString pinned}";
            pkgs.runCommand "ruff-pin" { } "touch $out";

          # The reposync tests import digest from the sibling ../discord directory.
          reposync-tests =
            pkgs.runCommand "reposync-tests"
              {
                nativeBuildInputs = [
                  (pkgs.python3.withPackages (ps: [
                    ps.click
                    ps.discord-webhook
                  ]))
                  pkgs.git
                ];
                reposync = cleanPythonSource ./packages/reposync;
                discord = cleanPythonSource ./packages/discord;
              }
              ''
                mkdir packages
                cp -r "$reposync" packages/reposync
                cp -r "$discord" packages/discord
                chmod -R u+w packages
                cd packages/reposync
                python -m unittest discover -p 'test_*.py' -v
                touch "$out"
              '';

          rebuild-tests =
            pkgs.runCommand "rebuild-tests"
              {
                nativeBuildInputs = [ pkgs.python3 ];
                src = cleanPythonSource ./packages/rebuild;
              }
              ''
                cp -r "$src" rebuild
                chmod -R u+w rebuild
                cd rebuild
                python -m unittest discover -p 'test_*.py' -v
                touch "$out"
              '';
        };

        devShells.default = pkgs.mkShell {
          buildInputs = [
            (pkgs.python3.withPackages pythonPackages)
            pkgs.poetry
            pkgs.treefmt
            pkgs.nixfmt-rfc-style
            pkgs.ruff
            pkgs.prettier
            pkgs.python3Packages.pre-commit-hooks
            pkgs.just
            pkgs.uv
          ];

          shellHook = ''
            echo "tools dev shell"
            echo "  just format           - format code"
            echo "  just test             - run the unit test suite"
            echo "  just lint             - lint without modifying"
            echo "  just clean            - remove build artifacts"
            echo "  just diff             - show pending changes"
            echo "  just deploy           - apply config"
            echo "  just bump             - increment patch version"
            echo "  just release          - bump and create GitHub release"
          '';
        };
      }
    );
}
