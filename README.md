### **Note:** If the link to the video is unable to be copied from the pdf, the link will also be provided here: https://drive.google.com/file/d/1-1HRVnVERLe5ht4cTql-R1M-1_3TFsvF/view?usp=sharing
# Networked Tic-Tac-Toe (TCP + Stateful Reconnection)

A multi-subnet, TCP-based Tic-Tac-Toe client-server application built for Cisco Modeling Labs (CML). The project demonstrates end-to-end Layer 3 routing, multi-pool DHCP, local DNS resolution, newline-delimited JSON application framing, and **stateful disconnect/reconnect recovery** with a 30-second grace timer and server-side state logging.

---

## Project Architecture & Topology

The application is deployed across a **1-Router, 3-Subnet** CML topology:

* **Router (`amp-R1` — Cisco IOS):**
  * Acts as the Default Gateway across all three subnets (`Gi0/1`, `Gi0/2`, `Gi0/3`).
  * Runs a multi-pool DHCP server allocating dynamic leases to Client Subnets A and B.
  * Runs an authoritative local DNS server (`ip dns server`) resolving `server.mancinasponce.edu` to `192.168.20.100` (including an `ipv6 host` entry to cleanly satisfy parallel `A`/`AAAA` lookups from Alpine Linux's `musl` libc resolver).
* **Game Server (`amp-Server` — Ubuntu Linux, `192.168.20.100`):**
  * Hosts `server.py` on Subnet C (`Gi0/3`), listening on `0.0.0.0:<port>`.
  * Maintains authoritative game state (3x3 board, turn order, scores, player shapes) protected by a `threading.Lock`.
  * Logs timestamped state snapshots and disconnect/reconnect events to `server_state.log`.
* **Game Clients (`amp-Client1` & `amp-Client2` — Alpine Linux):**
  * Run `client.py` on Subnets A (`Gi0/1`) and B (`Gi0/2`).
  * Resolve `server.mancinasponce.edu` dynamically via DNS (no hardcoded IPs required).

---

## Requirements

* **Python:** Python 3.8+ (uses only the Python Standard Library: `argparse`, `copy`, `json`, `logging`, `random`, `select`, `socket`, `struct`, `sys`, `threading`, `time`).
* **External Dependencies:** None (`pip` packages are not required; runs fully offline in CML).
* **Network Environment:** Cisco Modeling Labs (CML) with `amp-R1` configured for inter-subnet routing, DHCP, and DNS, or a local loopback environment (`127.0.0.1`) for standalone testing.
* **Note:** This can also work on a machine locally with three terminals opened up. By using localhost instead of the DNS address for -i, it will function as normal.

---

## Repository Layout

```text
.
├── .gitignore
├── README.md
├── ai_prompt.md
├── client.py
├── dns_resolving.pcap
├── sequence_diagram.md
├── server.py                   
├── sprint_0_sow.md
├── sprint_1_fsm.md
├── sprint_1_protocol.md
├── sprint_2_concurrency.md
├── sprint_4_dns_lookup.pcap
├── sprint_4_network_report.pdf
├── sprint_4_topology.yaml          
├── sprint_5_degraded_network.pcap 
└── sprint_5_report.pdf                      
```

---

## Setup & Execution Instructions

### 1. Verify Network & DNS Connectivity (CML)
On both Alpine client nodes (`amp-Client1` and `amp-Client2`), verify DHCP lease acquisition and DNS resolution against `amp-R1`:

```bash
nslookup server.mancinasponce.edu
ping -c 2 server.mancinasponce.edu
```

### 2. Start the Game Server (`amp-Server` / Ubuntu)
Launch `server.py` on a valid port (`1024–65535`):

```bash
python3 server.py -p 8080
```

The server binds to `0.0.0.0:8080` and begins logging to both the console and `server_state.log`.

### 3. Start the Game Clients (`amp-Client1` & `amp-Client2` / Alpine)
Launch `client.py` on both client nodes, targeting the server's DNS hostname:

```bash
python3 client.py -i server.mancinasponce.edu -p 8080
```

Press **Enter** at the lobby prompt on both clients to join the match.

---

## CLI Flags

### Server (`server.py`)
| Flag | Required | Description |
| :--- | :---: | :--- |
| `-p <port>` | Yes | TCP listening port (range `1024–65535`). Server binds to `0.0.0.0`. |
| `-h`, `--help` | No | Displays CLI usage information. |

### Client (`client.py`)
| Flag | Required | Description |
| :--- | :---: | :--- |
| `-i <hostname_or_ip>` | Yes | Server DNS hostname (e.g., `server.mancinasponce.edu`) or IP address. |
| `-p <port>` | Yes | Server TCP port (range `1024–65535`). |
| `-a <alias>`, `--alias <alias>` | No | Optional player alias/ID (`player_1`, `player_2`, `X`, `O`, `"Player X"`, `"Player O"`) for explicit stateful reconnection. |
| `-h`, `--help` | No | Displays CLI usage information. |

---

## Protocol & Stateful Reconnection Flow

All client-server communication uses **UTF-8 newline-delimited JSON (`\n`)** over TCP to handle stream fragmentation cleanly under degraded link conditions.

### Core Message Types
* `CONNECT` / `LOBBY_WAIT`: Initial handshake and player ID assignment (`player_1`, `player_2`).
* `GAME_START` / `ROLE`: Turn order selection and shape assignment (`X` or `O`).
* `PLAYER_TURN` / `STATE_UPDATE`: Move submission, server-side validation, and board/score broadcasts.
* `STATE_RESUME`: Sent to both clients upon reconnection to restore board grid, scores, shapes, and active turn.
* `GAME_OVER` / `RESTART` / `DISCONNECT`: Round completion, rematch voting, and graceful forfeit (`quit`).

### Stateful Disconnect & Reconnect Recovery
1. **Abrupt Disconnect:** If a client drops mid-match (`ConnectionResetError`, `BrokenPipeError`, `Ctrl+C`, or `Ctrl+Break`), the server catches the exception without crashing, marks the player `TEMPORARILY_DISCONNECTED`, saves a JSON state snapshot to `server_state.log`, notifies the remaining player via `STATE_UPDATE`, and starts a **30-second grace timer**.
2. **Reconnection (Within 30s):** The dropped player re-launches `client.py` with their alias (or without `-a` to auto-bind to the missing slot):
   ```bash
   python3 client.py -i server.mancinasponce.edu -p 8080 -a player_1
   ```
   The server cancels the grace timer, re-attaches the new socket, logs `[STATE_RESUMED]`, and sends `STATE_RESUME` to both clients so gameplay continues with zero state loss.
3. **Grace Period Expiration:** If 30 seconds elapse without reconnection, the server logs `[RECONNECT_GRACE_EXPIRED]`, awards an automatic win to the remaining connected player (`GAME_OVER`), and resets cleanly to `WAITING_FOR_PLAYERS`.
