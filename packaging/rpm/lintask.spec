# RPM package for Lintask (Fedora, openSUSE and other RPM distributions).
# Built by build-rpm.sh, which packs the checkout into Source0:
#     ./build-rpm.sh [VERSION]
#     sudo dnf install ./dist/lintask-*.noarch.rpm      (Fedora)
#     sudo zypper install ./dist/lintask-*.noarch.rpm   (openSUSE)
# PySide6 and psutil come as system packages, so no venv is needed.

%{!?pkg_version: %global pkg_version 1.3.7}

Name:           lintask
Version:        %{pkg_version}
Release:        1%{?dist}
Summary:        Task manager for Linux: processes, performance, services, benchmarks
# The project has no license file yet (see packaging/debian/copyright).
License:        LicenseRef-Unspecified
URL:            https://github.com/Epiklal/lintask
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

BuildRequires:  python3
Requires:       python3 >= 3.9
Requires:       python3dist(pyside6) >= 6.6
Requires:       python3dist(psutil)
# SMART values, memory modules, temperatures, GPU detection, the sudo rule.
Recommends:     smartmontools
Recommends:     dmidecode
Recommends:     (lm_sensors or sensors)
Recommends:     pciutils
Recommends:     sudo
# Benchmarks and the container overview.
Suggests:       sysbench
Suggests:       fio
Suggests:       glmark2
Suggests:       vkmark
Suggests:       docker

%description
Lintask is a task manager for Linux in the style of the Windows Task Manager:
processes, performance graphs for CPU, memory, disks, network and GPUs,
services, autostart, Docker containers, sensors, benchmarks, a history and
remote monitoring of other machines through a small HTTP server.

%prep
%autosetup -n %{name}-%{version}

%build
# Nothing to build, the bytecode is created in %%install.

%install
share=%{buildroot}%{_datadir}/%{name}
install -d "$share"
cp -p main.py "$share/"
cp -rp app pages widgets "$share/"
find "$share" \( -name __pycache__ -o -name '*.py[cod]' -o -name '*.swp' -o -name '.DS_Store' \) \
    -prune -exec rm -rf {} +
find "$share" -type d -exec chmod 755 {} +
# Not executable, so brp-mangle-shebangs leaves main.py alone.
find "$share" -type f -exec chmod 644 {} +
# Bytecode goes into the package too, so rpm knows it and removes it later.
python3 -m compileall -q -d %{_datadir}/%{name} "$share"

install -Dm755 packaging/arch/lintask %{buildroot}%{_bindir}/%{name}
# The old command keeps working after the rename.
ln -s %{name} %{buildroot}%{_bindir}/wintaskmanager
# Privileged helper for smartctl/dmidecode; the app creates the sudo rule for it.
install -Dm755 scripts/lintask-smartctl %{buildroot}%{_libexecdir}/%{name}/lintask-smartctl
# Shows the menu entry at once in running KDE Plasma sessions.
install -Dm755 packaging/refresh-menus %{buildroot}%{_libexecdir}/%{name}/refresh-menus

# Menu entry: same template as install.sh, only with the launcher from /usr/bin.
install -d %{buildroot}%{_datadir}/applications
sed -e 's|^Exec=.*|TryExec=lintask\nExec=lintask|' -e 's|^Icon=.*|Icon=%{name}|' lintask.desktop.in \
    > %{buildroot}%{_datadir}/applications/%{name}.desktop
chmod 644 %{buildroot}%{_datadir}/applications/%{name}.desktop
install -Dm644 packaging/icons/lintask.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/%{name}.svg
# AppStream data for software centers (GNOME Software, Discover).
install -Dm644 packaging/io.github.epiklal.lintask.metainfo.xml \
    %{buildroot}%{_datadir}/metainfo/io.github.epiklal.lintask.metainfo.xml

# Remote monitoring as a systemd service (optional, see %%post).
install -Dm644 packaging/debian/lintask-server.service \
    %{buildroot}/usr/lib/systemd/system/lintask-server.service
install -Dm600 packaging/debian/lintask-server.default \
    %{buildroot}%{_sysconfdir}/default/%{name}-server

install -Dm644 packaging/debian/copyright %{buildroot}%{_datadir}/licenses/%{name}/LICENSE

%post
systemctl daemon-reload >/dev/null 2>&1 || :
%{_libexecdir}/%{name}/refresh-menus >/dev/null 2>&1 || :
if [ "$1" -eq 1 ]; then
    cat <<'MSG'
Lintask: start it from the application menu or run  lintask  in a terminal.
Remote monitoring (optional):  sudo systemctl enable --now lintask-server
    Access token and port: /etc/default/lintask-server
MSG
fi

%preun
if [ "$1" -eq 0 ]; then
    systemctl disable --now lintask-server.service >/dev/null 2>&1 || :
fi

%postun
systemctl daemon-reload >/dev/null 2>&1 || :
if [ "$1" -ge 1 ]; then
    systemctl try-restart lintask-server.service >/dev/null 2>&1 || :
else
    # Also remove what the app set up (sudo rule for the helper, udev rule), but
    # only a sudo rule pointing at the packaged helper.
    if grep -qsE '/usr/(lib|libexec)/lintask/' /etc/sudoers.d/lintask-smartctl; then
        rm -f /etc/sudoers.d/lintask-smartctl
    fi
    rm -f /etc/udev/rules.d/99-lintask-rapl.rules
    # Leftovers such as __pycache__ from runs as root.
    rm -rf %{_datadir}/%{name}
fi

%files
%license %{_datadir}/licenses/%{name}/LICENSE
%doc README.md
%{_bindir}/%{name}
%{_bindir}/wintaskmanager
%{_datadir}/%{name}
%{_libexecdir}/%{name}
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/scalable/apps/%{name}.svg
%{_datadir}/metainfo/io.github.epiklal.lintask.metainfo.xml
/usr/lib/systemd/system/lintask-server.service
%config(noreplace) %attr(600,root,root) %{_sysconfdir}/default/%{name}-server

%changelog
* Mon Dec 28 2026 Epiklal <https://github.com/Epiklal> - 1.3.7-1
- Lower CPU use: the Processes, Docker, VMs and Sensors tabs only read while
  they are shown. With another tab open Lintask uses about 3% of one core
  instead of about 30%.
- AMD and Intel graphics: the per-program GPU files are read once for all
  tabs instead of up to four times.
- NVIDIA cards are read through NVML instead of starting nvidia-smi.
- The network column reads TCP counters from the kernel instead of starting
  ss, and the process list reads /proc directly.
- New "lintask --cpu-report" measures every data source and tab and saves
  the result to ~/lintask-cpu-report.txt.
- Remote servers: fixed 0% CPU with several clients, stale values after
  disconnecting and a crash when refreshing the autostart tab.
- Autostart: "Disable" also works under KDE, Xfce and systemd.

* Wed Dec 16 2026 Epiklal <https://github.com/Epiklal> - 1.3.6-1
- Docker: Start, Stop, Restart and Remove run in the background; stopping a
  container no longer freezes the window for up to 10 seconds.
- New VMs tab for Proxmox VE hosts: VMs and LXC containers with CPU, memory,
  uptime, GPU use and the graphics card of every guest.
- Several remote servers can be saved and switched between.
- Performance: a "SMART details" fold shows every SMART value of a disk and
  how the values developed.

* Thu Dec 10 2026 Epiklal <https://github.com/Epiklal> - 1.3.5-1
- Processes: the list no longer scrolls back to the selected process on every
  refresh; a click on the selected row, on the empty area or Escape deselects.
- Processes: new Disk and Network columns and the RAM speed in the RAM header.
- Switching or stopping the remote server no longer crashes the app.
- The GPU benchmark runs with vkmark on servers without a display and reports
  a missing benchmark tool instead of failing.
- KDE Plasma shows the menu entry right after installing.
* Wed Dec 09 2026 Epiklal <https://github.com/Epiklal> - 1.3.4-1
- NVIDIA cards show their PCIe link, PCIe receive and send rates and the JPEG
  engine load; before, an invalid nvidia-smi field hid all PCIe data.
- Server view: no CPU core groups of the local PC, one colour for all disks,
  and the mount points of each disk.
* Tue Dec 08 2026 Epiklal <https://github.com/Epiklal> - 1.3.3-1
- The network address of a card in a bridge or bond (e.g. nic0 in vmbr0 on
  Proxmox) is found on the bridge instead of showing none.
* Tue Dec 08 2026 Epiklal <https://github.com/Epiklal> - 1.3.2-1
- Server mode shows the server's own disks (SSD/HDD, activity, SMART), network
  adapter and address, RAM speed and temperature and memory modules; before, these
  came from the PC watching it.
- A server without a desktop sets up the hardware data with
  "lintask --setup-hardware".
* Mon Dec 07 2026 Epiklal <https://github.com/Epiklal> - 1.3.1-1
- Graph frames stay whole at a scale like 125 percent (e.g. a 1440p screen next to a
  Full HD one); before, the small graphs in the sidebar lost parts of them.
- The performance page fits small windows without scroll bars; the sidebar
  never scrolls with the page.
- The live graphs keep running while Lintask sits in the panel instead of
  starting empty when the window comes back.
* Sun Dec 06 2026 Epiklal <https://github.com/Epiklal> - 1.3.0-1
- Disk benchmark measures like CrystalDiskMark: SEQ1M Q8T1, SEQ1M Q1T1,
  RND4K Q32T1 and RND4K Q1T1, read and write, in MB/s with IOPS and latency.
- Share this PC: one switch in the settings lets another computer show this
  PC's data, found with Search network and an access code.
- Software centers show Lintask with icon, description and screenshots.
- Keep recording the history from a panel icon, optionally starting there at login.
- Starting Lintask again shows the running window instead of a second one.
- End task ends the whole process tree and force-kills what survives.
- Finding GPU clients no longer reads every open file in /proc.

* Fri Nov 06 2026 Epiklal <https://github.com/Epiklal> - 1.2.1-1
- The "Change graph to" submenu of the CPU page is no longer empty on Ubuntu.

* Fri Nov 06 2026 Epiklal <https://github.com/Epiklal> - 1.2.0-1
- CPU page shows each CCD with temperature, load, clock and power.
- Per-thread CPU graphs are grouped by CCD and socket.
- Tab width stays normal after switching back from the Windows 11 style.

* Wed Nov 04 2026 Epiklal <https://github.com/Epiklal> - 1.1.3-1
- RPM, AppImage, tarball and snap packages built and tested in CI.

* Wed Nov 04 2026 Epiklal <https://github.com/Epiklal> - 1.1.2-1
- RPM package next to the .deb and the Arch package.
