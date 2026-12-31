# Sourced by bootstrap.sh. A rerun of the install must not take away a knob the
# running install was given after it was installed.
#
# The install builds the gojira-install ConfigMap from gojira.env, writing every
# knob, blank when the file leaves one out. So a knob set on the cluster later
# (the image of the observe job after a new release of it, the runner set, the
# sizing agent's image) was blanked by the next rerun from a gojira.env that never
# had it: the observe keys went that way once (2026-10-01), and with a blank image
# the observe step is skipped with no error.
#
#   keep_running KEY ...
#
# For each KEY that gojira.env (or the environment) leaves empty, take the value
# the running install has, and say so. A KEY the file sets wins, as before. There
# is nothing to keep on a first install.
keep_running() {
  local key live
  for key in "$@"; do
    [ -z "${!key:-}" ] || continue
    live="$(kubectl -n gojira get configmap gojira-install -o "jsonpath={.data.${key}}" 2>/dev/null || true)"
    [ -n "$live" ] || continue
    export "$key=$live"
    echo "kept from the running install (not in gojira.env): $key"
  done
}
