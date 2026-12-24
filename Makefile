# make                  build the driver, with CURVES=1 for custom profiles
# make test             run the tests, which need no cooler
# make install          install what was built, as root
# make uninstall        remove what `make install` installed, with the same PREFIX
#
# PREFIX, DESTDIR, CC, CPPFLAGS, CFLAGS and LDFLAGS work as usual.

PREFIX ?= /usr/local
CFLAGS ?= -O2 -g
LDLIBS ?= -lhidapi-hidraw -lsensors
# Custom profiles are experimental, see the README
CURVES ?= 0

BINDIR ?= $(PREFIX)/bin
# systemd reads these below /usr and /usr/local only
UNITDIR ?= $(PREFIX)/lib/systemd/system
SYSUSERSDIR ?= $(PREFIX)/lib/sysusers.d
FISHDIR ?= $(PREFIX)/share/fish/vendor_completions.d

SOURCE := src/my_msi_driver.c
PROGRAM := build/coreliquid

ifneq ($(filter-out 0 1,$(CURVES)),)
$(error CURVES is 0 or 1)
endif
CURVES_1 := -DENABLE_CURVES

export COMPILE = $(CC) -Wall -Wextra $(CURVES_$(CURVES)) $(CPPFLAGS) $(CFLAGS) $(LDFLAGS) \
	$(SOURCE) -o $(PROGRAM) $(LDLIBS)

all: $(PROGRAM)

$(PROGRAM): $(SOURCE) build/command
	$(COMPILE)

# Changes with the settings, so that `make CURVES=1` after `make` builds again
build/command: FORCE
	@mkdir -p build
	@printf '%s\n' "$$COMPILE" | cmp -s - $@ || printf '%s\n' "$$COMPILE" > $@

test check:
	python3 -m unittest discover -s tests

# Doesn't build: that would be as root, and maybe with other settings than before
install:
	@if [ ! -e $(PROGRAM) ] || [ -n "$$(find $(SOURCE) -newer $(PROGRAM))" ]; then \
		echo "The driver isn't built, or is out of date: run 'make' first" >&2; exit 1; \
	fi
	install -d '$(DESTDIR)$(BINDIR)' '$(DESTDIR)$(UNITDIR)' '$(DESTDIR)$(SYSUSERSDIR)' \
		'$(DESTDIR)$(FISHDIR)'
	install -m 755 $(PROGRAM) coreliquidctl '$(DESTDIR)$(BINDIR)'
	bindir=$$(printf '%s' '$(BINDIR)' | sed 's/[&|\\]/\\&/g') && \
		sed "s|@BINDIR@|$$bindir|" my_msi_driver.service.in | \
		install -m 644 /dev/stdin '$(DESTDIR)$(UNITDIR)/my_msi_driver.service'
	install -m 644 coreliquid.sysusers '$(DESTDIR)$(SYSUSERSDIR)/coreliquid.conf'
	install -m 644 completions/coreliquidctl.fish '$(DESTDIR)$(FISHDIR)'
	@# A package leaves the group to the package manager of the system it ends up on
	@if [ -n '$(DESTDIR)' ]; then exit 0; fi; \
	if [ "$$(id -u)" != 0 ]; then \
		echo "Not root, so the coreliquid group was not created"; exit 0; \
	fi; \
	systemd-sysusers '$(SYSUSERSDIR)/coreliquid.conf' || groupadd -r -f coreliquid || \
		echo "The coreliquid group could not be created. Create it by hand." >&2; \
	echo "Next, join the group, log out and back in, and start the service:"; \
	echo "    sudo usermod -aG coreliquid <your user name>"; \
	echo "    sudo systemctl daemon-reload"; \
	echo "    sudo systemctl enable --now my_msi_driver"

uninstall:
	rm -f '$(DESTDIR)$(BINDIR)/coreliquid' '$(DESTDIR)$(BINDIR)/coreliquidctl' \
		'$(DESTDIR)$(UNITDIR)/my_msi_driver.service' \
		'$(DESTDIR)$(SYSUSERSDIR)/coreliquid.conf' \
		'$(DESTDIR)$(FISHDIR)/coreliquidctl.fish'
	@echo "Kept: the saved mode in /var/lib/coreliquid, and the coreliquid group"

FORCE:

.PHONY: all test check install uninstall FORCE
