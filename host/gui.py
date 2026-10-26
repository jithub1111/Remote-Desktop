"""Small window that shows how to connect: QR code, address, PIN, and status."""
import sys
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import qrcode
from PIL import ImageTk

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "RemoteDesktopHost"


def startup_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[:-len("python.exe")] + "pythonw.exe"  # no console window at login
    from pathlib import Path

    return f'"{exe}" "{Path(__file__).with_name("server.py")}" --minimized'


def get_startup():
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_VALUE)
            return True
    except OSError:
        return False


def set_startup(enabled):
    import winreg

    # CreateKeyEx also opens it; the Run key can be missing on a fresh profile.
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_VALUE)
            except FileNotFoundError:
                pass


def qr_image(text, size=240):
    qr = qrcode.QRCode(border=2, box_size=10)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    return img.resize((size, size))


def run(host):
    try:
        host.start_in_thread()
    except OSError as e:
        tk.Tk().withdraw()
        messagebox.showerror("Remote Desktop", f"Could not start on port {host.args.port}.\n"
                             f"Is Remote Desktop already running?\n\n{e}")
        return

    addresses = host.addresses()
    root = tk.Tk()
    root.title("Remote Desktop")
    root.resizable(False, False)

    frm = ttk.Frame(root, padding=20)
    frm.pack()

    ttk.Label(frm, text="Remote Desktop is running", font=("Segoe UI", 14, "bold")).pack()
    ttk.Label(frm, text="Scan with your phone or tablet camera to connect.").pack(pady=(4, 10))

    choice = tk.IntVar(value=0)
    if len(addresses) > 1:
        picker = ttk.Frame(frm)
        picker.pack(pady=(0, 8))
        seen = set()
        for i, (label, _) in enumerate(addresses):
            # one button per kind; extra home addresses go behind "try another address"
            if label in seen:
                continue
            seen.add(label)
            ttk.Radiobutton(picker, text=label, value=i, variable=choice,
                            command=lambda: show_url()).pack(side="left", padx=6)

    qr_label = ttk.Label(frm)
    qr_label.pack()

    url_var = tk.StringVar()
    ttk.Label(frm, textvariable=url_var, font=("Segoe UI", 11)).pack(pady=(10, 0))

    def show_url():
        url = addresses[choice.get()][1]
        url_var.set(url)
        photo = ImageTk.PhotoImage(qr_image(url))
        qr_label.configure(image=photo)
        qr_label.image = photo

    show_url()
    if len(addresses) > len({label for label, _ in addresses}):
        def next_url():
            label = addresses[choice.get()][0]
            same = [i for i, (lb, _) in enumerate(addresses) if lb == label]
            choice.set(same[(same.index(choice.get()) + 1) % len(same)])
            show_url()

        ttk.Button(frm, text="Not working? Try another address", command=next_url).pack(pady=(4, 0))

    if any("Tailscale" in label for label, _ in addresses) and not host.ts_name:
        ttk.Label(frm, text="Tip: turn on HTTPS Certificates in the Tailscale admin console\n"
                            "to get rid of the security warning on your phone.",
                  foreground="#888", justify="center").pack(pady=(8, 0))
    if not any("Tailscale" in label for label, _ in addresses):
        ttk.Label(frm, text="To connect when you're away from home, install Tailscale\n"
                            "on this PC and your phone (see the setup guide).",
                  foreground="#888", justify="center").pack(pady=(8, 0))

    ttk.Label(frm, text="Your PIN:").pack(pady=(12, 0))
    pin_var = tk.StringVar(value=host.pin)
    ttk.Label(frm, textvariable=pin_var, font=("Consolas", 22, "bold")).pack()

    def change_pin():
        new = simpledialog.askstring("Change PIN", "New PIN (4 to 10 digits):", parent=root)
        if new is None:
            return
        try:
            host.change_pin(new.strip())
        except ValueError as e:
            messagebox.showerror("Remote Desktop", str(e))
            return
        pin_var.set(host.pin)

    ttk.Button(frm, text="Change PIN", command=change_pin).pack(pady=(2, 0))

    status_var = tk.StringVar()
    ttk.Label(frm, textvariable=status_var, foreground="#2a7").pack(pady=(10, 0))

    def refresh():
        clients = list(host.status.clients)
        status_var.set(f"Connected: {', '.join(sorted(set(clients)))}" if clients else "Waiting for a device to connect")
        root.after(1000, refresh)

    refresh()

    ttk.Separator(frm).pack(fill="x", pady=12)
    opts = ttk.Frame(frm)
    opts.pack(fill="x")
    if sys.platform == "win32":
        startup_var = tk.BooleanVar(value=get_startup())

        def toggle_startup():
            try:
                set_startup(startup_var.get())
            except OSError as e:
                messagebox.showerror("Remote Desktop", f"Could not change the startup setting:\n{e}")
                startup_var.set(get_startup())

        ttk.Checkbutton(opts, text="Start with Windows", variable=startup_var,
                        command=toggle_startup).pack(anchor="w")

    def forget():
        if messagebox.askyesno("Remote Desktop", "Forget all remembered phones and tablets?\n"
                               "They will need the PIN again."):
            host.auth.forget_all()

    ttk.Button(opts, text="Forget remembered devices", command=forget).pack(anchor="w", pady=(6, 0))
    ttk.Label(frm, text="Closing this window stops remote access.", foreground="#888").pack(pady=(12, 0))

    if host.args.minimized:
        root.iconify()
    if host.args.gui_test_seconds:  # CI: prove the window builds, then exit
        root.update()
        print(f"gui ok: {root.winfo_width()}x{root.winfo_height()}, addresses={addresses}")
        root.after(int(host.args.gui_test_seconds * 1000), root.destroy)
    root.mainloop()
