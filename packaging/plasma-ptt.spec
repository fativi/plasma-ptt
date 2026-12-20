Name:           plasma-ptt
Version:        1.2.0
Release:        1%{?dist}
Summary:        Wayland-compatible push-to-talk daemon for KDE Plasma and PipeWire
BuildArch:      noarch

License:        GPLv3
URL:            https://github.com/fativi/plasma-ptt
Source0:        %{name}-%{version}.tar.gz

Requires:       python3-evdev
Requires:       python3-pyqt6

%description
Plasma Push-to-Talk (PTT) is a lightweight daemon that reads raw hardware
events from /dev/input/ for system-wide microphone muting and unmuting,
without relying on window focus or Wayland keyloggers.

%prep
%autosetup -n plasma-ptt

%build
# Nothing to build natively

%install
rm -rf $RPM_BUILD_ROOT
make DESTDIR=$RPM_BUILD_ROOT PREFIX=/usr install

%post
echo "================================================================"
echo " You need to be in the 'input' group to read hardware events."
echo " Run: sudo usermod -aG input \$USER"
echo " Then reboot or completely log out and log back in."
echo "================================================================"
echo "To enable the service, run the following as your normal user:"
echo "systemctl --user enable --now plasma-ptt.service"

%files
/usr/bin/plasma-ptt
/usr/lib/systemd/user/plasma-ptt.service
/usr/share/applications/plasma-ptt.desktop
/usr/share/plasma-ptt/sounds/

%changelog
* Sun Dec 20 2026 Brian <fativi@github.com> - 1.2.0-1
- Keep Push-to-Talk active with live config preview while Setup dialog is open (reverting cleanly on Cancel)
- Establish initial Triton HID button baseline on connect to prevent stray triggers after capture

* Sun Dec 20 2026 Brian <fativi@github.com> - 1.1.0-1
- Add direct passive hidraw support for the 2026 Steam Controller (Puck/Wired/BLE), including rear grip buttons (L4/R4/L5/R5)
- Discover virtual (uinput) and Bluetooth input devices, add EV_ABS D-pad/trigger support, and add Auto-detect button capture
- Filter out non-capturable and duplicate lizard-mode devices and fix dynamic hotplug reconnection

* Mon May 18 2026 Brian <fativi@github.com> - 1.0-1
- Initial RPM release
