# Igloo

Keep the Linux apps you rely on ready for later. Igloo searches configured APT repositories, the Snap Store, and configured Flatpak remotes, then builds portable ZIP archives with the app package, required runtime files, and clear install instructions.

![Igloo app interface](assets/igloo-main.png)

## What you can archive

- **Available APT, Snap, and Flatpak apps** can be searched and archived without deploying the app first.
- **Installed APT packages, Snaps, and Flatpak apps** can be archived from the Installed view.
- Each archive records the app name, package ID, version, architecture, Linux distribution, and release.

Igloo does not install an app into your regular system or user installation when it creates an archive. Flatpak downloads use a temporary isolated installation, then package the app and runtimes. If a required APT package cannot be downloaded, Igloo reports the missing package instead of saving an incomplete bundle.

## Start Igloo

Igloo runs on Linux. You need Python 3.10 or newer. Snap search and downloads require snapd. Flatpak search and downloads require Flatpak and at least one configured remote. Debian and Ubuntu users may need to install Python's virtual environment support first:

```bash
sudo apt install python3 python3-venv
```

From the project directory, start the app:

```bash
./start.sh
```

The script creates a local `.venv`, installs Flask, starts Igloo, and opens the app in your browser. The service listens on `127.0.0.1`. If the usual port is busy, Igloo picks the next available port and prints its address in the terminal.

## Create and use an archive

1. In **Applications**, open **Available**, choose APT, Snap, or Flatpak in the source filter, then search for a package. Search needs at least two characters.
2. Select **Create ZIP**. Igloo downloads the app and its required packages without installing them.
3. When the task finishes, select **Download ZIP**. You can also find the same file later in **Archive library**.
4. Extract the ZIP on a compatible Linux system and follow its `README.txt`.

An APT ZIP contains the selected `.deb` file at its root, dependency packages under `dependencies/`, a human-readable `README.txt`, and a machine-readable `archive.json`. The included instructions install the bundle with APT.

A Snap ZIP contains the `.snap` package and its signed `.assert` file at the root. Any required base snap is placed under `dependencies/` with its assertion. The README lists the commands to verify and install the files with snapd.

A Flatpak ZIP contains a portable OSTree repository under `dependencies/flatpak-repository/`. The repository includes the app and its runtime dependencies. The included `README.txt` shows how to add the repository and install the app with Flatpak.

## Choose an archive location

By default, Igloo stores archives in the `archives/` folder beside the app. To change it, select **Change location** under **Archive location** in the app, enter a folder path, then save. Igloo creates the folder if needed and uses it for future archives. Existing archives stay where they are.

For scripted setups, set `APP_ARCHIVE_HOME` before starting Igloo. A location saved in the app takes precedence over that environment variable. Use **Use default** in the app to clear the saved location and return to the default folder.

Keep each ZIP intact when moving it to another computer.
