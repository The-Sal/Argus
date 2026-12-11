"""
Satellite Systems – This module is responsible for installing and managing all the satellite systems that are part of the Argus project.
As of August 2026 there are the following subsystems:
– WpDaemon: C++ re-write of WireProxyServer to cut RAM by ~96%
– APDB: Rust write of a custom database for the Polymarket Dispatcher to cut RAM in the dispatcher ~80%
– ACS: Argus Crypto Stack, the Rust shared library that signs Lighter and Hyperliquid actions
"""
import os
import sys
import glob
import json
import time
import shutil
import socket
import hashlib
import logging
import platform
import traceback
import subprocess
from argus.wireproxy import wrapper
from utils3 import Container, networking


_addrs_and_hashes = {
    'WpDaemon': 'https://github.com/The-Sal/WpDaemon/releases/download/v1.0.2/builds.zip', 
    'APDB': 'https://github.com/The-Sal/argus-polymarket-db/releases/download/v2.2.0',
    'ACS': 'https://github.com/The-Sal/argus-crypto-stack/releases/download/v1.0.0'
}

# sha256 of every ACS release asset, by target triple. This code signs orders with private keys, so a download
# that does not match is never installed. Update these together with the version in `_addrs_and_hashes['ACS']`.
_acs_sha256 = {
    'aarch64-apple-darwin': '74a251aea54074b11b57fa3cda756389f5c734d7e22744daeca4a9c9b4767ebd',
    'x86_64-apple-darwin': '462f8a5eaf402278b7b2fec8162cfebdd599564925b30ad21e6abb6df2a906cb',
    'x86_64-unknown-linux-gnu': 'b799f3b6937f13fdd8d84b1e517e51f187eb4223779298489e398244587ec926',
    'aarch64-unknown-linux-gnu': '219f9af891c14b84c54e9cb59bdd56e4bb583efaba293ff3059095604807e546',
    'armv7-unknown-linux-gnueabihf': '48975914dc5993894d34ee746ab5e2ec7b4f26e36e74abc5f5866160c8939507',
}




class GenericError(Exception):
    pass

class UnableToInstall(GenericError):
    pass

class UnableToUpdate(GenericError):
    pass

class UnableToStartSidecar(GenericError):
    pass

class ChecksumMismatch(UnableToInstall):
    """A downloaded artifact is not the pinned one. Never worked around by another install method."""

class GenericSatelliteSys:
    def check_installed(self) -> bool:
        """
        Check if the satellite system is installed.
        Returns:
            bool: True if installed, False otherwise.
        """
        raise NotImplementedError("This method should be implemented by subclasses.")

    def install(self):
        """
        Install the satellite system. Raise an exception if installation fails.
        :raises UnableToInstall: If installation fails.
        :return: None
        """
        raise NotImplementedError("This method should be implemented by subclasses.")

    def update(self):
        """
        Update the satellite system. Raise an exception if update fails.
        :raises UnableToUpdate: If update fails.
        :return: None
        """
        raise NotImplementedError("This method should be implemented by subclasses.")

    def start_sidecar(self):
        """
        Start the satellite system. Raise an exception if start fails.
        :return: None
        """
        raise NotImplementedError("This method should be implemented by subclasses.")

    def stop_sidecar(self):
        """
        Stop the satellite system. Raise an exception if stop fails.
        :return: None
        """
        raise NotImplementedError("This method should be implemented by subclasses.")

    def is_running(self):
        """
        Returns True if the satellite system is running, False otherwise.
        :return:
        """
        raise NotImplementedError("This method should be implemented by subclasses.")

    @staticmethod
    def target_triple() -> str:
        system = platform.system()
        machine = platform.machine().lower()

        arch_map = {
            "amd64": "x86_64", "x86_64": "x86_64", "x64": "x86_64",
            "i386": "i686", "i686": "i686", "x86": "i686",
            "arm64": "aarch64", "aarch64": "aarch64",
            "armv7l": "armv7", "armv6l": "arm",
        }
        arch = arch_map.get(machine, machine)

        if system == "Darwin":
            return f"{arch}-apple-darwin"

        if system == "Linux":
            libc = "gnu"
            # musl loader file is the most reliable signal (e.g. Alpine)
            if glob.glob("/lib/ld-musl-*.so.1") or glob.glob("/lib64/ld-musl-*.so.1"):
                libc = "musl"
            elif not platform.libc_ver()[0]:
                # glibc undetectable -> double check with ldd
                try:
                    out = subprocess.run(["ldd", "--version"],
                                         capture_output=True, text=True)
                    if "musl" in (out.stdout + out.stderr).lower():
                        libc = "musl"
                except FileNotFoundError:
                    pass

            if arch == "armv7":
                return f"armv7-unknown-linux-{libc}eabihf"  # hardfloat is the norm now
            return f"{arch}-unknown-linux-{libc}"

        if system == "Windows":
            abi = "gnu" if "GCC" in platform.python_compiler() else "msvc"
            return f"{arch}-pc-windows-{abi}"

        raise RuntimeError(f"unsupported platform: {system} {machine}")

    @staticmethod
    def get_name() -> str:
        return subprocess.check_output(['uname', '-sm']).decode().strip().replace(" ", "-").lower()

    @staticmethod
    def platform_normal(some_str) -> str:
        return some_str.replace("-", "").replace("_", "").replace(" ", "").lower().strip()

    def satellite_sys_name(self) -> str:
        return self.__class__.__name__

def get_sidecar_path() -> str:
    pth = os.path.expanduser("~/.argus/sidecars")
    os.makedirs(pth, exist_ok=True)
    return pth

class WpDaemon(GenericSatelliteSys):
    def __init__(self):
        super().__init__()
        self.addr = _addrs_and_hashes['WpDaemon']
        self.install_path = os.path.join(get_sidecar_path(), "WpDaemon")  # binary location
        self.log_path = "/tmp/WpDaemon.log"

    def install(self):
        with Container():
            session = networking.Session()
            session.downloadFile(
                self.addr,
                "builds.zip",
                lambda x: print("\rDownloading WpDaemon: {:.2f}%".format(x*100), end="\r")
            )
            subprocess.check_call(['unzip', 'builds.zip'])
            daemon = "builds/{}/WpDaemon".format(self.get_name())
            print("Expecting Daemon:", daemon)
            if os.path.exists(daemon):
                print("Found Daemon:", daemon)
                subprocess.check_call(['cp', daemon, self.install_path])
                subprocess.check_call(['file', self.install_path])
            else:
                raise UnableToInstall("WpDaemon binary not found in the downloaded archive. Available daemons: {}".format(os.listdir("builds/")))

    def check_installed(self) -> bool:
        return os.path.exists(self.install_path)

    def update(self):
        self.install()

    def start_sidecar(self):
        if not self.check_installed():
            raise UnableToStartSidecar("WpDaemon is not installed.")
        with open(self.log_path, "a") as log:
            subprocess.Popen([
                self.install_path,
                "--daemon",
            ], start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True
            )

    def stop_sidecar(self):
        subprocess.check_call(['killall', 'WpDaemon'])

class ArgusPolymarketDB(GenericSatelliteSys):
    def __init__(self):
        self.addr = _addrs_and_hashes["APDB"]
        self.install_path = os.path.join(get_sidecar_path(), "APDB")


    def install_from_source(self):
        with Container():
            print('Installing APDB from source... This may take a while.')
            subprocess.check_call(['git', 'clone', 'https://github.com/The-Sal/argus-polymarket-db'])
            os.chdir('argus-polymarket-db')
            subprocess.check_call(['cargo', 'build', '--release'])

            try:
                subprocess.check_call(['./target/release/argus-polymarket-db', '--version'])
            except subprocess.CalledProcessError as e:
                raise UnableToInstall("APDB binary is not executable. Error: {}".format(e))

            subprocess.check_call(['cp', 'target/release/argus-polymarket-db', self.install_path])


    def install(self):
        self.stop_sidecar()
        try:
            with Container():
                session = networking.Session()
                triple = self.target_triple()
                url = f"{self.addr}/{triple}_argus-polymarket-db"
                print("Downloading APDB from:", url)
                session.downloadFile(
                    url,
                    "apdb",
                    lambda x: print("\rDownloading APDB: {:.2f}%".format(x * 100), end="\r")
                )
                file = self.platform_normal(subprocess.check_output(['file', 'apdb']).decode().strip())
                arch = platform.architecture()
                for arch_str in arch:
                    if self.platform_normal(arch_str) not in file:
                        raise UnableToInstall(f"Downloaded APDB binary architecture mismatch: {file} vs {arch}")

                subprocess.check_call(['chmod', '+x', 'apdb'])
                print('Correct Architecture Found:', ' '.join(arch))
                print('Running final tests...')
                try:
                    subprocess.check_call(['./apdb', '--version'])
                except subprocess.CalledProcessError as e:
                    raise UnableToInstall("APDB binary is not executable. Error: {}".format(e))

                subprocess.check_call(['cp', 'apdb', self.install_path])
        except Exception as e:
            print("The following error occurred while installing APDB:", e)
            traceback.print_exc()
            print("Attempting to install APDB from source...")
            self.install_from_source()

    def check_installed(self) -> bool:
        return os.path.exists(self.install_path)

    def update(self):
        self.install()

    @staticmethod
    def _write_dot_env():
        """
        Replaces whatever is in SOCKS5_ADDRS (if it exists) with the current value from BIND_ADDRESS
        This is to enable a seamless transition from the prior version of Argus where it did not deal
        with these environment variables. This fn automatically translates native Argus env vars into those
        understood and used by APDB. Moreover, this fn keeps the BIND_ADDRESS and SOCKS5_ADDRS in sync with the
        BIND_ADDRESS as the authoritative source of truth. Systems without a BIND_ADDRESS will not have a SOCKS5_ADDRS
        written to the .env file, APDB will attempt a direct connection to Polymarket.
        :return:
        """
        from argus._argus_utils import load_dotenv
        load_dotenv()
        BIND_ADDRESS = wrapper.start_proxy_and_return_bind('POLYMARKET')
        if BIND_ADDRESS is None:
            return
        try:
            read_dot_env = open(".env", "r").read()
        except FileNotFoundError:
            read_dot_env = ""
        found = False
        for line in read_dot_env.split("\n"):
            if line.startswith("SOCKS5_ADDRS"):
                print("Replacing SOCKS5_ADDRS in .env")
                read_dot_env = read_dot_env.replace(line, f"SOCKS5_ADDRS='socks5://{BIND_ADDRESS}'")
                found = True
        if not found:
            read_dot_env += f"\nSOCKS5_ADDRS='socks5://{BIND_ADDRESS}'\n"
        open(".env", "w").write(read_dot_env)

    def start_sidecar(self):
        """
        Attempts to start the APDB server. This function will wait until the server is ready to accept connections, including
        the long startup time (if using a proxy) to build the initial database. This is the same amount of time and UX experience
        as the builtin db which had to do essentially the same thing. There will be automatic logs as the system goes through its
        start-up process, however, once this fn is over, it will stop printing logs (however, users can still access). This fn will
        also invoke WireProxy subsystem as it respects the WIREPROXY_MAPPING_<DISPATCHER> convention. In this instance it will
        work with WIREPROXY_MAPPING_POLYMARKET just like all other Polymarket related subsystems. The DB is fully integrated
        with all conventions within the Argus project incl UNSAFE_RAPID_CONNECTION–esc functionality builtin to the APDB directly.
        :return:
        """
        self._write_dot_env()
        self.stop_sidecar()
        # start the wireproxy server for polymarket
        _ = wrapper.start_proxy_and_return_bind('POLYMARKET')

        fd = open("/tmp/argus_polymarket_db.log", "w")
        read_fd = open("/tmp/argus_polymarket_db.log", "r")
        try:
            print('Logging to /tmp/argus_polymarket_db.log')
            # noinspection all
            self._subproc = subprocess.Popen([
                self.install_path,
            ], start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=fd,
                stderr=fd,
                close_fds=True
            )
            time_waited = 0
            while True:
                try:
                    self.get_version_number()
                    break
                except (OSError, ConnectionRefusedError):
                    time.sleep(0.1)
                    if time_waited % 5 == 0:
                        print(f'Waiting for APDB to start... {time_waited:.1f}s', end='\r')
                    log_content = read_fd.read()
                    if len(log_content) > 3:
                        print("[APDB LOG]", log_content, end='')
                    sys.stdout.flush()
                    time_waited += 0.1
                    if self._subproc.poll() is not None:
                        raise UnableToStartSidecar(
                            "APDB failed to start. Please check the log file for more details: /tmp/argus_polymarket_db.log")
        finally:
            fd.close()
            read_fd.close()

    def stop_sidecar(self):
        subprocess.Popen(['killall', 'APDB', 'argus-polymarket-db'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()

    @staticmethod
    def get_version_number():
        """
        Requests the version number from the APDB server
        :return:
        """
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(os.environ.get("APDB_BIND_ADDRESS", "/tmp/argus_polymarket_db.sock"))
        msg = {"op": "db_info"}
        s.sendall(json.dumps(msg).encode("utf-8") + b"\n")
        response_raw = s.recv(1024).decode("utf-8")
        try:
            response = json.loads(response_raw)
            s.close()
            return response['db_version']
        except (json.JSONDecodeError, KeyError) as e:
            raise Exception(f"Failed to parse response from APDB: {response_raw}") from e

    def is_running(self):
        """
        Checks if the unix domain socket is reachable
        :return:
        """
        try:
            _ = self.get_version_number()
            return True
        except (OSError, ConnectionRefusedError):
            return False

    def is_latest(self):
        """
        Ensure that the running version of APDB is the pinned version for this release of Argus.
        :return:
        """
        version = subprocess.check_output([self.install_path, '--version']).decode().strip().split(" ")[-1]
        expected_version = "Argus Polymarket Database {}".format(_addrs_and_hashes['APDB'].split('/')[-1]).split(" ")[-1]
        if version != expected_version:
            print("APDB version mismatch. Expected:", expected_version, "Actual:", version)
            os.remove(self.install_path)
            print("Reinstalling APDB...")
            self.install()


class ArgusCryptoStack(GenericSatelliteSys):
    """
    The Argus Crypto Stack shared library. Unlike the other satellites it is not a process: dispatchers load
    it with `ctypes` (see `argus.perpetuals.shared.acs`), so there is nothing to start or stop.

    A shared library cannot be asked for its `--version`, so the pin is enforced by the install location:
    each release lives in its own `sidecars/ACS/<tag>/` directory, and bumping the pinned URL makes
    `check_installed` false until the new release has been downloaded.
    """

    def __init__(self):
        self.addr = _addrs_and_hashes['ACS']
        self.version = self.addr.split('/')[-1]
        self.extension = 'dylib' if platform.system() == 'Darwin' else 'so'
        self.install_path = os.path.join(
            get_sidecar_path(), 'ACS', self.version, f'libargus_crypto_stack.{self.extension}'
        )

    def install(self):
        """
        Download the pinned release for this platform, verify its checksum and install it. Falls back to
        building the same tag from source when there is no asset for this platform or it cannot be
        downloaded or loaded. A checksum mismatch raises instead of falling back.
        :raises UnableToInstall: If installation fails.
        """
        triple = self.target_triple()
        expected = _acs_sha256.get(triple)
        if expected is None:
            print(f"No prebuilt ACS for {triple}, installing from source...")
            self.install_from_source()
            return

        try:
            with Container():
                url = f"{self.addr}/{triple}_argus-crypto-stack.{self.extension}"
                print("Downloading ACS from:", url)
                downloaded = os.path.abspath(f"acs.{self.extension}")
                networking.Session().downloadFile(
                    url,
                    downloaded,
                    lambda x: print("\rDownloading ACS: {:.2f}%".format(x * 100), end="\r")
                )
                with open(downloaded, 'rb') as f:
                    actual = hashlib.sha256(f.read()).hexdigest()
                if actual != expected:
                    raise ChecksumMismatch(f"ACS checksum mismatch for {url}: expected {expected}, got {actual}")
                print("\nChecksum verified")
                self._load_check_and_place(downloaded)
        except ChecksumMismatch:
            raise
        except Exception as e:
            print("The following error occurred while installing ACS:", e)
            traceback.print_exc()
            self.install_from_source()

    def install_from_source(self):
        """Build the pinned tag with cargo and install the result."""
        with Container():
            print(f'Installing ACS {self.version} from source... This may take a while.')
            subprocess.check_call(['git', 'clone', '--depth', '1', '--branch', self.version,
                                   'https://github.com/The-Sal/argus-crypto-stack'])
            os.chdir('argus-crypto-stack')
            subprocess.check_call(['cargo', 'build', '--release'])
            self._load_check_and_place(os.path.abspath(f'target/release/libargus_crypto_stack.{self.extension}'))

    def _load_check_and_place(self, library: str):
        """
        Make sure `library` loads (in a throwaway interpreter) and exports the signer, then move it into place
        atomically. Never overwrite the installed file in place: a running dispatcher has it mapped.
        """
        check = 'import ctypes, sys; lib = ctypes.CDLL(sys.argv[1]); lib.HlSignAction; lib.SignCreateOrder'
        try:
            subprocess.check_call([sys.executable, '-c', check, library])
        except subprocess.CalledProcessError as e:
            raise UnableToInstall(f"ACS library cannot be loaded: {e}")
        os.makedirs(os.path.dirname(self.install_path), exist_ok=True)
        staging = f"{self.install_path}.{os.getpid()}.tmp"
        shutil.copyfile(library, staging)
        os.replace(staging, self.install_path)
        print("Installed ACS", self.version, "to", self.install_path)

    def check_installed(self) -> bool:
        return os.path.exists(self.install_path)

    def ensure(self):
        """Install the pinned release if it is not already there. Dispatchers call this on startup."""
        if not self.check_installed():
            logging.info('Installing Argus Crypto Stack %s...', self.version)
            self.install()

    def update(self):
        self.install()

    def start_sidecar(self):
        print("ACS is a library, there is no process to start.")

    def stop_sidecar(self):
        print("ACS is a library, there is no process to stop.")

    def is_running(self):
        """There is no process; "running" means the pinned library is installed."""
        return self.check_installed()


def cli():
    """
    Command line interface for managing satellite systems.
    """
    import argparse

    parser = argparse.ArgumentParser(description="Manage Argus Satellite Systems")
    parser.add_argument("system", choices=["WpDaemon", "APDB", "ACS"], help="Satellite system to manage")
    parser.add_argument("action", choices=["install", "update", "start", "stop", "status"], help="Action to perform")

    args = parser.parse_args()

    if args.system == "WpDaemon":
        system = WpDaemon()
    elif args.system == "APDB":
        system = ArgusPolymarketDB()
    elif args.system == "ACS":
        system = ArgusCryptoStack()
    else:
        raise ValueError("Unknown system: {}".format(args.system))

    if args.action == "install":
        system.install()
    elif args.action == "update":
        system.update()
    elif args.action == "start":
        system.start_sidecar()
    elif args.action == "stop":
        system.stop_sidecar()
    elif args.action == "status":
        print("Running:", system.is_running())
    else:
        raise ValueError("Unknown action: {}".format(args.action))

if __name__ == '__main__':
    pass
    # apdb.install_from_source()
    # apdb.install()
    # apdb.stop_sidecar()
    # apdb.start_sidecar()
    # print(apdb.is_running())
    # print(apdb.get_version_number())