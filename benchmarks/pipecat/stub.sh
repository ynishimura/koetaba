#!/bin/sh
# Stands in for a command in the script tests. macOS spends a third of a second
# on every new executable, so the tests link to this one and only write a body.
. "$0.body"
