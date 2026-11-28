# Dev convenience wrapper. Run `make` or `make help` for the target list.
# Override BUILDDIR=... to change the Meson build directory.

BUILDDIR    ?= _build
PREFIX      ?= $(HOME)/.local
FLATPAK_DIR ?= build-flatpak
APP_ID      := io.github.adwaidsuresh123.Wallwisp
MANIFEST    := pkgs/flatpak/$(APP_ID).json

.DEFAULT_GOAL := help

# --- Python dev environment (uv) --------------------------------------------

sync: ## Create/refresh the uv dev environment (uses system PyGObject)
	uv venv --system-site-packages
	uv sync

run: install ## Install into PREFIX and run it in debug mode (via the uv env)
	uv run python $(PREFIX)/bin/wallwisp -d

lint: ## Lint the sources with ruff
	uv run ruff check src/

format: ## Auto-format the sources with ruff
	uv run ruff format src/

# --- Meson build ------------------------------------------------------------

$(BUILDDIR):
	meson setup --prefix=$(PREFIX) $(BUILDDIR)

build: $(BUILDDIR) ## Configure (if needed) and compile
	meson compile -C $(BUILDDIR)

install: $(BUILDDIR) ## Install into PREFIX (default ~/.local, no sudo)
	meson install -C $(BUILDDIR)

uninstall: $(BUILDDIR) ## Remove a previous install from PREFIX
	@test -f $(BUILDDIR)/meson-logs/install-log.txt || meson install -C $(BUILDDIR) >/dev/null
	ninja -C $(BUILDDIR) uninstall

# --- Translations (gettext, via Meson) --------------------------------------

pot: $(BUILDDIR) ## Regenerate po/wallwisp.pot (with a filled-in header)
	meson compile -C $(BUILDDIR) wallwisp-pot
	sed -i \
		-e "s/SOME DESCRIPTIVE TITLE\./Wallwisp - Video wallpaper for Linux/" \
		-e "s/Copyright (C) YEAR THE PACKAGE'S COPYRIGHT HOLDER/Copyright (C) 2022 Jeff Shee (jeffshee8969@gmail.com)/" \
		po/wallwisp.pot

update-po: $(BUILDDIR) ## Merge the template into the per-language .po files
	meson compile -C $(BUILDDIR) wallwisp-update-po

# --- Flatpak ----------------------------------------------------------------

pypi-deps: ## Regenerate pkgs/flatpak/pypi-deps.json from pyproject.toml
	./pkgs/flatpak/generate-pypi-deps.sh

flatpak: ## Build & install the Flatpak (pulls SDK/Platform from flathub)
	flatpak-builder --user --install --force-clean \
		--install-deps-from=flathub $(FLATPAK_DIR) $(MANIFEST)

bundle: ## Build the release files wallwisp.flatpak and wallwisp.flatpak.sha256
	flatpak-builder --user --force-clean --install-deps-from=flathub \
		--repo=.flatpak/repo $(FLATPAK_DIR) $(MANIFEST)
	flatpak build-bundle --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo \
		.flatpak/repo wallwisp.flatpak $(APP_ID)
	sha256sum wallwisp.flatpak > wallwisp.flatpak.sha256

# --- Housekeeping -----------------------------------------------------------

clean: ## Remove build directories and tool caches
	rm -rf $(BUILDDIR) $(FLATPAK_DIR) .flatpak-builder .ruff_cache

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| sort \
		| awk 'BEGIN {FS = ":.*?## "} {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

.PHONY: sync run lint format build install uninstall pot update-po pypi-deps flatpak bundle clean help
