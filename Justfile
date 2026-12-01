# pfa: everyday commands. Run `just` to list them. Install with `brew install just`.
#
# Every recipe is a thin wrapper, so nothing here is required: the same things
# work as `uv run pfa ...`.

# The finance directory the recipes act on. Override: `just home=~/pfa-demo status`
home := env("PFA_HOME", home_directory() / "finance")
# The port the app serves on. Override: `just port=8766 install`
port := "8765"

pfa := "uv run pfa --home " + quote(home)

# list the recipes
[private]
default:
    @{{ just_executable() }} --list --unsorted

# ---- run all the time (macOS) ---------------------------------------------------

# start pfa at every login and keep it running; safe to run again
[group('always on (macOS)')]
install: sync
    {{ pfa }} service install --port {{ port }}

# is it running, on which finance directory, and where is the log
[group('always on (macOS)')]
status:
    -@{{ pfa }} service status

# open the app in the browser
[group('always on (macOS)')]
open:
    open http://127.0.0.1:{{ port }}

# show what the app last printed; `just logs -f` keeps following
[group('always on (macOS)')]
logs *args:
    @{{ pfa }} service logs {{ args }}

# restart, for example after editing pfa.toml
[group('always on (macOS)')]
restart:
    {{ pfa }} service restart

# pull the latest code, install what it needs, restart
[group('always on (macOS)')]
update:
    git pull --ff-only
    uv sync
    {{ pfa }} service restart

# stop, and stay stopped across logins, until `just start`
[group('always on (macOS)')]
stop:
    {{ pfa }} service stop

# start again after `just stop`
[group('always on (macOS)')]
start:
    {{ pfa }} service start

# stop and remove the service; the finance directory is untouched
[group('always on (macOS)')]
uninstall:
    {{ pfa }} service uninstall

# ---- run by hand ------------------------------------------------------------------

# run the app in this terminal until Ctrl+C
[group('by hand')]
serve: sync
    {{ pfa }} serve --port {{ port }}

# check the setup: hledger, git, the model, disk encryption, the service
[group('by hand')]
doctor:
    {{ pfa }} doctor

# build a finance directory of made-up statements to try the app with
[group('by hand')]
demo dir="~/pfa-demo": sync
    uv run pfa demo {{ dir }} --import
    @echo "Now: just home={{ dir }} serve"

# ---- development ------------------------------------------------------------------

# install dependencies into the virtualenv
[group('development')]
sync:
    uv sync

# run the tests (needs hledger); extra arguments go to pytest
[group('development')]
test *args:
    uv run pytest {{ args }}

# lint
[group('development')]
lint:
    uv run ruff check src tests

# lint, then test
[group('development')]
check: lint test
