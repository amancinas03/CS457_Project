import argparse
import copy
import json
import logging
import random
import socket
import threading
import time

# Default protocol constants
IP_ADDR = "0.0.0.0"
SERVER_HOSTNAME_LABEL = "server.mancinasponce.edu"
ROOM_ID = "rm-1"
TURN_TIMEOUT = 30.0            # 30-second inactivity timeout per FSM diagram
RECONNECT_GRACE_PERIOD = 30.0  # 30-second grace period for stateful reconnect
LOG_FILE = "server_state.log"

# Configure server-side logger (outputs to both console and server_state.log)
logger = logging.getLogger("TicTacToeServer")
logger.setLevel(logging.INFO)
_log_formatter = logging.Formatter(
    "[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
if not logger.handlers:
    _file_handler = logging.FileHandler(LOG_FILE, mode="a", encoding="utf-8")
    _file_handler.setFormatter(_log_formatter)
    _stream_handler = logging.StreamHandler()
    _stream_handler.setFormatter(_log_formatter)
    logger.addHandler(_file_handler)
    logger.addHandler(_stream_handler)

# Shared resources protected by game_lock
game_lock = threading.Lock()
clients = {}           # {"player_1": socket, "player_2": socket}
client_buffers = {}    # {"player_1": "", "player_2": ""}
points = {"player_1": 0, "player_2": 0}
player_shapes = {}     # {"player_1": "X", "player_2": "O"}
rematch_votes = set()

# Stateful disconnect & reconnect preservation structures
player_status = {}     # {"player_1": "CONNECTED"|"TEMPORARILY_DISCONNECTED"}
reconnect_timers = {}  # {"player_1": threading.Timer}
reconnect_epochs = {"player_1": 0, "player_2": 0}
saved_state = {}       # In-memory snapshot of preserved match state
paused_prev_state = None
last_turn_change_time = time.time()

board = [["", "", ""], ["", "", ""], ["", "", ""]]
game_state = "INIT"
active_player = None
player_go_first = None
last_loser = None

# Event used to coordinate lobby resets when a match concludes
match_done_event = threading.Event()


def parse_args():
    """Parses and validates CLI arguments for the server (-h, -p)."""
    parser = argparse.ArgumentParser(
        description="Tic-Tac-Toe TCP Game Server"
    )
    parser.add_argument(
        "-p",
        dest="port",
        metavar="<port>",
        type=int,
        required=True,
        help="Listening port (required; range 1024-65535; binds to 0.0.0.0).",
    )
    args = parser.parse_args()
    if not (1024 <= args.port <= 65535):
        parser.error("Port number (-p) must be in the range 1024-65535.")
    return args


def save_and_log_state_locked(event_name, detail):
    """
    Captures an in-memory snapshot of the current game state and writes
    a structured log entry to stdout and server_state.log.
    Must be called while holding game_lock.
    """
    global saved_state
    saved_state = {
        "timestamp": int(time.time()),
        "event": event_name,
        "room_id": ROOM_ID,
        "game_state": game_state,
        "paused_prev_state": paused_prev_state,
        "active_player": active_player,
        "player_go_first": player_go_first,
        "player_shapes": dict(player_shapes),
        "player_status": dict(player_status),
        "scores": dict(points),
        "board": copy.deepcopy(board),
    }
    logger.info(
        "[%s] %s | Preserved State Snapshot: %s",
        event_name,
        detail,
        json.dumps(saved_state),
    )


def get_overall_winner_text(scores_dict):
    """Determines the overall winner based on whoever has the most points."""
    p1 = scores_dict.get("player_1", 0)
    p2 = scores_dict.get("player_2", 0)
    if p1 > p2:
        return f"player_1 Wins Overall ({p1} to {p2})"
    if p2 > p1:
        return f"player_2 Wins Overall ({p2} to {p1})"
    return f"Match Tied ({p1} to {p2})"


def send_json(sock, payload):
    """Serializes dictionary to JSON and appends a newline delimiter (\\n)."""
    raw_msg = json.dumps(payload) + "\n"
    sock.sendall(raw_msg.encode("utf-8"))


def broadcast_json(payload):
    """Sends a single JSON message to all currently connected players."""
    for _, sock in list(clients.items()):
        try:
            send_json(sock, payload)
        except (
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            socket.timeout,
            OSError,
        ):
            pass


def send_state_update(message_text=None):
    """
    Sends personalized STATE_UPDATE to each player matching the sequence
    diagram: Board, Turn (active_player), Turn Status (turn: True/False),
    and Scores.
    """
    for pid, sock in list(clients.items()):
        is_turn = (game_state == "PLAYER_TURN") and (pid == active_player)
        msg = message_text or (
            f"{active_player}, please make your move."
            if is_turn
            else f"Waiting for {active_player} to make a move..."
        )
        payload = {
            "msg_type": "STATE_UPDATE",
            "board": board,
            "active_player": active_player,
            "turn": is_turn,
            "scores": points,
            "message": msg,
            "timestamp": int(time.time()),
        }
        try:
            send_json(sock, payload)
        except (
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            socket.timeout,
            OSError,
        ):
            pass


def send_state_resume_locked(message_text):
    """
    Sends STATE_RESUME to all connected clients with the preserved board,
    scores, player shapes, and active turn. Must be called under game_lock.
    """
    for pid, sock in list(clients.items()):
        is_turn = (game_state == "PLAYER_TURN") and (pid == active_player)
        payload = {
            "msg_type": "STATE_RESUME",
            "assigned_player_id": pid,
            "player_shape": player_shapes.get(pid, ""),
            "board": board,
            "active_player": active_player,
            "turn": is_turn,
            "scores": points,
            "message": message_text,
            "timestamp": int(time.time()),
        }
        try:
            send_json(sock, payload)
        except (
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            socket.timeout,
            OSError,
        ):
            pass


def parse_buffered_lines(recv_buf, sock):
    """Extracts complete newline-delimited JSON messages from recv_buf."""
    messages = []
    while "\n" in recv_buf:
        line, recv_buf = recv_buf.split("\n", 1)
        line = line.rstrip("\r").strip()
        if line:
            try:
                messages.append(json.loads(line))
            except json.JSONDecodeError:
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": "ERROR: Malformed JSON packet.",
                    },
                )
    return messages, recv_buf


def validate_player_id(player_id):
    """Checks if the player making the move is the active player."""
    return player_id == active_player


def validate_empty_space(row, col):
    """Validates board boundaries and checks that the target cell is empty."""
    if not isinstance(row, int) or not isinstance(col, int):
        return False
    if row < 0 or row > 2 or col < 0 or col > 2:
        return False
    return board[row][col] == ""


def check_winner(b):
    """Checks rows, columns, and diagonals for a winning 3-in-a-row."""
    lines = [
        # Rows
        [b[0][0], b[0][1], b[0][2]],
        [b[1][0], b[1][1], b[1][2]],
        [b[2][0], b[2][1], b[2][2]],
        # Columns
        [b[0][0], b[1][0], b[2][0]],
        [b[0][1], b[1][1], b[2][1]],
        [b[0][2], b[1][2], b[2][2]],
        # Diagonals
        [b[0][0], b[1][1], b[2][2]],
        [b[0][2], b[1][1], b[2][0]],
    ]
    for line in lines:
        if line[0] != "" and line[0] == line[1] == line[2]:
            return True
    return False


def draw(b):
    """Returns True if all cells are filled and no winner exists."""
    return all(cell != "" for row in b for cell in row)


def reset_board():
    """Resets the 3x3 board for a new game."""
    global board
    board = [["", "", ""], ["", "", ""], ["", "", ""]]


def handle_reconnect_timeout(disconnected_pid, expected_epoch):
    """
    Fires after RECONNECT_GRACE_PERIOD (30s) if the disconnected player
    did not rejoin. Concludes the match and awards an automatic win to
    the remaining connected player.
    """
    global game_state
    with game_lock:
        if (
            match_done_event.is_set()
            or game_state == "CLEANUP"
            or reconnect_epochs.get(disconnected_pid) != expected_epoch
            or player_status.get(disconnected_pid) != "TEMPORARILY_DISCONNECTED"
        ):
            return

        other_pid = (
            "player_2" if disconnected_pid == "player_1" else "player_1"
        )
        other_sock = clients.get(other_pid)

        game_state = "GAME_OVER"
        if other_pid in points and other_sock is not None:
            points[other_pid] += 1
        overall_winner = get_overall_winner_text(points)

        save_and_log_state_locked(
            "RECONNECT_GRACE_EXPIRED",
            f"{disconnected_pid} did not reconnect within "
            f"{int(RECONNECT_GRACE_PERIOD)}s. {other_pid} wins automatically.",
        )

        if other_sock:
            try:
                send_json(
                    other_sock,
                    {
                        "msg_type": "GAME_OVER",
                        "final": True,
                        "results": (
                            f"{other_pid} Wins by Forfeit | {overall_winner}"
                        ),
                        "scores": points,
                        "message": (
                            f"{disconnected_pid} failed to reconnect within "
                            f"{int(RECONNECT_GRACE_PERIOD)} seconds. "
                            f"{other_pid} wins automatically! "
                            f"Final Winner: {overall_winner}. "
                            "Returning to lobby."
                        ),
                    },
                )
            except OSError:
                pass

        game_state = "CLEANUP"
        cleanup_session_locked()


def handle_disconnect(
    disconnected_pid,
    reason="abruptly disconnected",
    graceful_forfeit=False,
    failed_sock=None,
    allow_reconnect=True,
):
    """
    Handles sudden disconnections (EOF, ConnectionResetError,
    BrokenPipeError, TimeoutError) or graceful DISCONNECT messages across
    all FSM phases. Mid-game abrupt disconnects preserve state for 30s.
    """
    global game_state, paused_prev_state
    with game_lock:
        if game_state == "CLEANUP":
            return

        # Ignore stale disconnect events from an already-replaced socket
        if (
            failed_sock is not None
            and clients.get(disconnected_pid) is not failed_sock
        ):
            return

        other_pid = (
            "player_2" if disconnected_pid == "player_1" else "player_1"
        )
        other_sock = clients.get(other_pid)
        disc_sock = clients.get(disconnected_pid)

        # 1a. Disconnect while waiting in lobby -> simply free the slot
        if game_state == "WAITING_FOR_PLAYERS":
            logger.info(
                "[DISCONNECT_LOBBY] %s disconnected while waiting in lobby "
                "(%s). Freeing slot.",
                disconnected_pid,
                reason,
            )
            clients.pop(disconnected_pid, None)
            client_buffers.pop(disconnected_pid, None)
            player_status.pop(disconnected_pid, None)
            if disc_sock:
                try:
                    disc_sock.close()
                except OSError:
                    pass
            return

        # 1b. Disconnect during setup/shape assignment phase
        if game_state in (
            "ASSIGN_ROLES",
            "GAME_START",
        ):
            logger.info(
                "[DISCONNECT_SETUP] %s disconnected during %s (%s).",
                disconnected_pid,
                game_state,
                reason,
            )
            game_state = "CLEANUP"
            if other_sock:
                try:
                    send_json(
                        other_sock,
                        {
                            "msg_type": "ERROR",
                            "message": (
                                f"{disconnected_pid} disconnected during "
                                f"setup ({reason}). Returning to lobby."
                            ),
                        },
                    )
                except OSError:
                    pass

        # 2. Abrupt disconnect mid-game -> Preserve State (30s Grace Window)
        elif (
            game_state in ("PLAYER_TURN", "EVALUATE_MOVE", "PAUSED_RECONNECT")
            and not graceful_forfeit
            and allow_reconnect
        ):
            clients.pop(disconnected_pid, None)
            client_buffers[disconnected_pid] = ""
            if disc_sock:
                try:
                    disc_sock.close()
                except OSError:
                    pass

            if game_state != "PAUSED_RECONNECT":
                paused_prev_state = "PLAYER_TURN"
                game_state = "PAUSED_RECONNECT"

            player_status[disconnected_pid] = "TEMPORARILY_DISCONNECTED"

            # Cancel any previous timer for this player and start fresh 30s timer
            old_timer = reconnect_timers.pop(disconnected_pid, None)
            if old_timer:
                old_timer.cancel()

            reconnect_epochs[disconnected_pid] = (
                reconnect_epochs.get(disconnected_pid, 0) + 1
            )
            epoch = reconnect_epochs[disconnected_pid]

            save_and_log_state_locked(
                "TEMPORARILY_DISCONNECTED",
                f"{disconnected_pid} dropped ({reason}). Holding game state "
                f"in memory for {int(RECONNECT_GRACE_PERIOD)}s grace period.",
            )

            if other_sock:
                try:
                    send_json(
                        other_sock,
                        {
                            "msg_type": "STATE_UPDATE",
                            "board": board,
                            "active_player": active_player,
                            "turn": False,
                            "scores": points,
                            "disconnected_player": disconnected_pid,
                            "player_status": "TEMPORARILY_DISCONNECTED",
                            "grace_period": int(RECONNECT_GRACE_PERIOD),
                            "message": (
                                f"{disconnected_pid} disconnected ({reason}). "
                                f"Waiting for reconnect... They have "
                                f"{int(RECONNECT_GRACE_PERIOD)} seconds to "
                                "rejoin before you win automatically."
                            ),
                            "timestamp": int(time.time()),
                        },
                    )
                except OSError:
                    pass

            timer = threading.Timer(
                RECONNECT_GRACE_PERIOD,
                handle_reconnect_timeout,
                args=(disconnected_pid, epoch),
            )
            timer.daemon = True
            reconnect_timers[disconnected_pid] = timer
            timer.start()
            return

        # 3. Graceful forfeit or inactivity timeout during active gameplay
        elif game_state in (
            "PLAYER_TURN",
            "EVALUATE_MOVE",
            "PAUSED_RECONNECT",
        ):
            game_state = "GAME_OVER"
            if other_pid in points:
                points[other_pid] += 1
            overall_winner = get_overall_winner_text(points)
            save_and_log_state_locked(
                "FORFEIT_GAME_OVER",
                f"{disconnected_pid} forfeited/timed out ({reason}). "
                f"{other_pid} awarded win.",
            )
            if other_sock:
                try:
                    if graceful_forfeit:
                        forfeit_msg = (
                            f"{disconnected_pid} forfeited the game. "
                            f"{other_pid} wins by forfeit! "
                            f"Final Winner: {overall_winner}. "
                            "Returning to lobby."
                        )
                    else:
                        forfeit_msg = (
                            f"Connection to {disconnected_pid} lost "
                            f"({reason}). {other_pid} wins automatically! "
                            f"Final Winner: {overall_winner}. "
                            "Returning to lobby."
                        )
                    send_json(
                        other_sock,
                        {
                            "msg_type": "GAME_OVER",
                            "final": True,
                            "results": (
                                f"{other_pid} Wins by Forfeit | "
                                f"{overall_winner}"
                            ),
                            "scores": points,
                            "message": forfeit_msg,
                        },
                    )
                except OSError:
                    pass
            game_state = "CLEANUP"

        # 4. Disconnect during GAME_OVER (player declined rematch)
        elif game_state == "GAME_OVER":
            game_state = "CLEANUP"
            overall_winner = get_overall_winner_text(points)
            final_payload = {
                "msg_type": "GAME_OVER",
                "final": True,
                "results": overall_winner,
                "scores": points,
                "message": (
                    f"{disconnected_pid} declined the rematch. "
                    f"Match concluded! Final Winner: {overall_winner}. "
                    "Returning to lobby."
                ),
            }
            for target_sock in (other_sock, disc_sock):
                if target_sock:
                    try:
                        send_json(target_sock, final_payload)
                    except OSError:
                        pass

        else:
            game_state = "CLEANUP"

        cleanup_session_locked()


def cleanup_session_locked():
    """
    Cancels pending reconnect timers, half-closes write side (TCP FIN) first
    so the remaining client can read the final ERROR or GAME_OVER packet
    without receiving a TCP RST, then closes all sockets.
    """
    global paused_prev_state, saved_state

    for timer in list(reconnect_timers.values()):
        timer.cancel()
    reconnect_timers.clear()
    for pid in list(reconnect_epochs.keys()):
        reconnect_epochs[pid] += 1

    sockets_to_close = list(clients.values())
    for sock in sockets_to_close:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    # Brief pause to allow final packet delivery before closing descriptor
    time.sleep(0.15)

    for sock in sockets_to_close:
        try:
            sock.close()
        except OSError:
            pass

    clients.clear()
    client_buffers.clear()
    player_shapes.clear()
    player_status.clear()
    rematch_votes.clear()
    saved_state = {}
    paused_prev_state = None
    reset_board()
    match_done_event.set()


def start_assignment_phase():
    """Transitions from WAITING_FOR_PLAYERS -> ASSIGN_ROLES -> GAME_START."""
    global game_state, player_go_first, active_player, last_turn_change_time
    with game_lock:
        if len(clients) < 2 or match_done_event.is_set():
            return
        game_state = "ASSIGN_ROLES"
        reset_board()
        player_shapes.clear()
        rematch_votes.clear()

        # On rematch after a win, losing player goes first; else random
        if last_loser in ("player_1", "player_2"):
            player_go_first = last_loser
        else:
            player_go_first = random.choice(list(clients.keys()))

        active_player = player_go_first
        game_state = "GAME_START"
        last_turn_change_time = time.time()

        for pid, sock in list(clients.items()):
            player_status[pid] = "CONNECTED"
            if pid == player_go_first:
                msg = (
                    f"{player_go_first} goes first. "
                    "Please select your shape (X or O)"
                )
            else:
                msg = (
                    f"{player_go_first} goes first and is selecting "
                    "their shape (X or O). Please wait..."
                )
            try:
                send_json(
                    sock,
                    {
                        "msg_type": "GAME_START",
                        "board": board,
                        "player_go_first": player_go_first,
                        "message": msg,
                    },
                )
            except OSError:
                pass


def process_message(player_id, msg, sock):
    """Processes a single deserialized JSON message according to the FSM."""
    global game_state, active_player, last_loser, last_turn_change_time

    msg_type = msg.get("msg_type")

    # 1. CONNECT message
    if msg_type == "CONNECT":
        with game_lock:
            if clients.get(player_id) is not sock:
                return
            host_label = msg.get("client_host", SERVER_HOSTNAME_LABEL)
            if len(clients) < 2:
                wait_msg = (
                    "Successfully connected to server. "
                    "Waiting for Player 2..."
                )
            else:
                wait_msg = "Both players connected. Initializing game..."

            send_json(
                sock,
                {
                    "msg_type": "LOBBY_WAIT",
                    "room_id": ROOM_ID,
                    "assigned_player_id": player_id,
                    "server_host": host_label,
                    "message": wait_msg,
                },
            )
        return

    # 2. DISCONNECT message (forfeit in gameplay or decline in GAME_OVER)
    if msg_type == "DISCONNECT":
        handle_disconnect(
            player_id,
            reason="client sent DISCONNECT",
            graceful_forfeit=True,
            failed_sock=sock,
            allow_reconnect=False,
        )
        return

    # 3. ROLE selection during GAME_START
    if msg_type == "ROLE":
        with game_lock:
            if clients.get(player_id) is not sock:
                return
            if game_state != "GAME_START":
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": (
                            "ERROR: Role selection is not currently active."
                        ),
                    },
                )
                return

            if player_id != player_go_first:
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": (
                            "ERROR: Wait for your turn to select a shape."
                        ),
                    },
                )
                return

            chosen_shape = str(msg.get("shape", "")).strip().upper()
            if chosen_shape not in ("X", "O"):
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": (
                            "ERROR: Invalid shape choice. "
                            "Please choose 'X' or 'O'."
                        ),
                    },
                )
                send_json(
                    sock,
                    {
                        "msg_type": "GAME_START",
                        "board": board,
                        "player_go_first": player_go_first,
                        "message": (
                            f"{player_go_first} goes first. "
                            "Please select your shape (X or O)"
                        ),
                    },
                )
                return

            other_pid = "player_2" if player_id == "player_1" else "player_1"
            other_shape = "O" if chosen_shape == "X" else "X"
            player_shapes[player_id] = chosen_shape
            player_shapes[other_pid] = other_shape

            game_state = "PLAYER_TURN"
            active_player = player_go_first
            last_turn_change_time = time.time()

            save_and_log_state_locked(
                "ROLES_ASSIGNED",
                f"{player_id}={chosen_shape}, {other_pid}={other_shape}",
            )

            send_state_update(
                f"Roles assigned: {player_id} is {chosen_shape}, "
                f"{other_pid} is {other_shape}. "
                f"{active_player}, please make your move."
            )
        return

    # 4. PLAYER_TURN (or MOVE per sequence diagram)
    if msg_type in ("PLAYER_TURN", "MOVE"):
        with game_lock:
            if clients.get(player_id) is not sock:
                return
            if game_state == "PAUSED_RECONNECT":
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": (
                            "Match is paused while waiting for disconnected "
                            "opponent to reconnect."
                        ),
                    },
                )
                return

            if game_state != "PLAYER_TURN":
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": (
                            "ERROR: Game is not currently in the "
                            "PLAYER_TURN state."
                        ),
                    },
                )
                return

            game_state = "EVALUATE_MOVE"

            sent_pid = msg.get("player_id", player_id)
            if (
                not validate_player_id(sent_pid)
                or not validate_player_id(player_id)
            ):
                game_state = "PLAYER_TURN"
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": "Wait for your turn",
                    },
                )
                return

            payload = msg.get("payload", {})
            row = payload.get("row", msg.get("row"))
            col = payload.get("col", msg.get("col"))

            if not validate_empty_space(row, col):
                game_state = "PLAYER_TURN"
                send_json(
                    sock,
                    {
                        "msg_type": "ERROR",
                        "message": "Move not valid, please try again",
                    },
                )
                return

            # Record valid move on the shared board
            board[row][col] = player_shapes[player_id]

            # Evaluate win or draw
            if check_winner(board):
                game_state = "GAME_OVER"
                points[player_id] += 1
                last_loser = (
                    "player_2" if player_id == "player_1" else "player_1"
                )
                active_player = None
                last_turn_change_time = time.time()
                leader_text = get_overall_winner_text(points)
                p_shape = player_shapes[player_id]
                save_and_log_state_locked(
                    "ROUND_WIN",
                    f"{player_id} ({p_shape}) placed at ({row}, {col}) "
                    "and won.",
                )
                send_state_update(
                    f"{player_id} ({p_shape}) placed at "
                    f"({row}, {col}) and won!"
                )
                broadcast_json(
                    {
                        "msg_type": "GAME_OVER",
                        "final": False,
                        "results": (
                            f"{player_id} Wins Round! "
                            f"(Leader: {leader_text})"
                        ),
                        "scores": points,
                        "message": (
                            f"{player_id} won the round! "
                            f"Scores: {points}. Rematch? (yes/no)"
                        ),
                    }
                )
                return

            if draw(board):
                game_state = "GAME_OVER"
                last_loser = None
                active_player = None
                last_turn_change_time = time.time()
                leader_text = get_overall_winner_text(points)
                save_and_log_state_locked(
                    "ROUND_DRAW",
                    f"Board full after {player_id} placed at ({row}, {col}).",
                )
                send_state_update("Board is full!")
                broadcast_json(
                    {
                        "msg_type": "GAME_OVER",
                        "final": False,
                        "results": f"Draw (Leader: {leader_text})",
                        "scores": points,
                        "message": (
                            "Game ended in a Draw. No points awarded "
                            "to any player. Rematch? (yes/no)"
                        ),
                    }
                )
                return

            # Swap active player and return to PLAYER_TURN
            if active_player == "player_1":
                active_player = "player_2"
            else:
                active_player = "player_1"

            game_state = "PLAYER_TURN"
            last_turn_change_time = time.time()
            save_and_log_state_locked(
                "MOVE_RECORDED",
                f"{player_id} ({player_shapes[player_id]}) placed at "
                f"({row}, {col}).",
            )
            send_state_update()
        return

    # 5. RESTART message (Rematch voting in GAME_OVER state)
    if msg_type == "RESTART":
        need_restart = False
        with game_lock:
            if clients.get(player_id) is not sock:
                return
            if game_state != "GAME_OVER":
                overall_winner = get_overall_winner_text(points)
                send_json(
                    sock,
                    {
                        "msg_type": "GAME_OVER",
                        "final": True,
                        "results": overall_winner,
                        "scores": points,
                        "message": (
                            "Opponent declined the rematch. "
                            f"Final Winner: {overall_winner}. "
                            "Returning to lobby."
                        ),
                    },
                )
                return

            rematch_votes.add(player_id)
            if len(rematch_votes) < 2:
                send_json(
                    sock,
                    {
                        "msg_type": "LOBBY_WAIT",
                        "room_id": ROOM_ID,
                        "assigned_player_id": player_id,
                        "server_host": SERVER_HOSTNAME_LABEL,
                        "message": (
                            "Rematch accepted. "
                            "Waiting for opponent's decision..."
                        ),
                    },
                )
            else:
                need_restart = True

        if need_restart:
            start_assignment_phase()
        return

    # Unknown message type
    send_json(
        sock,
        {
            "msg_type": "ERROR",
            "message": f"ERROR: Unrecognized msg_type '{msg_type}'.",
        },
    )


def handle_reconnect_attempt(new_sock, new_addr):
    """
    Handles incoming TCP connections while a match is active. If a player is
    TEMPORARILY_DISCONNECTED, matches their alias/ID (accepting player_1,
    player_2, X, O, Player X, Player O, or automatically binding the missing
    slot), cancels the 30s grace timer, sends STATE_RESUME to both players,
    and resumes handle_client() on the new socket.
    """
    global game_state, paused_prev_state, last_turn_change_time

    new_sock.settimeout(5.0)
    raw_buf = ""
    handshake_msg = None

    try:
        while "\n" not in raw_buf:
            chunk = new_sock.recv(1024)
            if not chunk:
                new_sock.close()
                return
            raw_buf += chunk.decode("utf-8", errors="replace")

        first_line, leftover_buf = raw_buf.split("\n", 1)
        handshake_msg = json.loads(first_line.rstrip("\r").strip())
    except (
        OSError,
        socket.timeout,
        TimeoutError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ):
        try:
            new_sock.close()
        except OSError:
            pass
        return

    matched_pid = None
    with game_lock:
        disconnected_pids = [
            pid
            for pid, status in player_status.items()
            if status == "TEMPORARILY_DISCONNECTED"
        ]

        if (
            match_done_event.is_set()
            or game_state != "PAUSED_RECONNECT"
            or not disconnected_pids
        ):
            try:
                send_json(
                    new_sock,
                    {
                        "msg_type": "ERROR",
                        "message": (
                            "Game room is currently full. Returning to lobby."
                        ),
                    },
                )
            except OSError:
                pass
            try:
                new_sock.close()
            except OSError:
                pass
            return

        requested_id = (
            handshake_msg.get("player_alias")
            or handshake_msg.get("player_id")
        )

        if requested_id:
            norm_req = str(requested_id).strip().lower()
            for pid in disconnected_pids:
                shape = player_shapes.get(pid, "").lower()
                valid_aliases = {pid.lower()}
                if shape:
                    valid_aliases.update({shape, f"player {shape}"})
                if norm_req in valid_aliases:
                    matched_pid = pid
                    break

            if not matched_pid:
                try:
                    send_json(
                        new_sock,
                        {
                            "msg_type": "ERROR",
                            "message": (
                                f"Alias '{requested_id}' does not match "
                                f"disconnected player ({disconnected_pids}). "
                                "Returning to lobby."
                            ),
                        },
                    )
                except OSError:
                    pass
                try:
                    new_sock.close()
                except OSError:
                    pass
                return
        else:
            # Automatically re-bind to the missing disconnected player slot
            matched_pid = disconnected_pids[0]

        # Cancel grace timer and invalidate stale timer callbacks
        timer = reconnect_timers.pop(matched_pid, None)
        if timer:
            timer.cancel()
        reconnect_epochs[matched_pid] = (
            reconnect_epochs.get(matched_pid, 0) + 1
        )

        # Re-attach new socket to active session
        clients[matched_pid] = new_sock
        client_buffers[matched_pid] = ""
        player_status[matched_pid] = "CONNECTED"

        still_missing = [
            pid
            for pid, status in player_status.items()
            if status == "TEMPORARILY_DISCONNECTED"
        ]

        if not still_missing:
            game_state = paused_prev_state or "PLAYER_TURN"
            paused_prev_state = None
            last_turn_change_time = time.time()
            save_and_log_state_locked(
                "STATE_RESUMED",
                f"{matched_pid} reconnected from {new_addr}. Grace timer "
                "canceled; resuming match without state loss.",
            )
            send_state_resume_locked(
                f"{matched_pid} reconnected! Match resumed without state loss. "
                f"Active turn: {active_player}."
            )
        else:
            save_and_log_state_locked(
                "PARTIAL_RECONNECT",
                f"{matched_pid} reconnected from {new_addr}; still waiting "
                f"for {still_missing}.",
            )
            try:
                send_json(
                    new_sock,
                    {
                        "msg_type": "STATE_RESUME",
                        "assigned_player_id": matched_pid,
                        "player_shape": player_shapes.get(matched_pid, ""),
                        "board": board,
                        "active_player": active_player,
                        "turn": False,
                        "scores": points,
                        "message": (
                            f"Reconnected as {matched_pid}. Still waiting for "
                            f"{still_missing[0]} to reconnect..."
                        ),
                        "timestamp": int(time.time()),
                    },
                )
            except OSError:
                pass

    # Continue serving the reconnected player on this worker thread
    handle_client(new_sock, new_addr, matched_pid, initial_buffer=leftover_buf)


def handle_client(
    client_socket,
    client_address,
    player_id,
    initial_buffer="",
):
    """Thread worker bound to a single connected player."""
    client_socket.settimeout(1.0)
    recv_buf = initial_buffer

    try:
        # Process any messages that arrived right after reconnect handshake
        if "\n" in recv_buf:
            messages, recv_buf = parse_buffered_lines(recv_buf, client_socket)
            for msg in messages:
                process_message(player_id, msg, client_socket)
                if match_done_event.is_set():
                    return

        while not match_done_event.is_set():
            with game_lock:
                if clients.get(player_id) is not client_socket:
                    break

            try:
                data = client_socket.recv(1024)
            except (socket.timeout, TimeoutError):
                # Enforce TURN_TIMEOUT strictly against the active/pending player
                timed_out = False
                with game_lock:
                    if (
                        match_done_event.is_set()
                        or clients.get(player_id) is not client_socket
                    ):
                        break
                    if game_state in (
                        "WAITING_FOR_PLAYERS",
                        "PAUSED_RECONNECT",
                        "ASSIGN_ROLES",
                        "EVALUATE_MOVE",
                        "CLEANUP",
                    ):
                        continue
                    if (
                        game_state == "PLAYER_TURN"
                        and player_id != active_player
                    ):
                        continue
                    if (
                        game_state == "GAME_START"
                        and player_id != player_go_first
                    ):
                        continue
                    if (
                        game_state == "GAME_OVER"
                        and player_id in rematch_votes
                    ):
                        continue
                    if time.time() - last_turn_change_time >= TURN_TIMEOUT:
                        timed_out = True

                if timed_out:
                    logger.info(
                        "[TIMEOUT] %s timed out after %ss of inactivity.",
                        player_id,
                        TURN_TIMEOUT,
                    )
                    handle_disconnect(
                        player_id,
                        reason="TimeoutError (30s inactivity)",
                        failed_sock=client_socket,
                        allow_reconnect=False,
                    )
                    break
                continue

            if not data:
                # 0-byte TCP FIN / EOF detected
                logger.info(
                    "[EOF] 0-byte EOF received from %s (%s).",
                    player_id,
                    client_address,
                )
                handle_disconnect(
                    player_id,
                    reason="TCP EOF (0 bytes)",
                    failed_sock=client_socket,
                    allow_reconnect=True,
                )
                break

            recv_buf += data.decode("utf-8", errors="replace")
            messages, recv_buf = parse_buffered_lines(recv_buf, client_socket)

            for msg in messages:
                process_message(player_id, msg, client_socket)
                if match_done_event.is_set():
                    break

    except (
        ConnectionResetError,
        ConnectionAbortedError,
        BrokenPipeError,
    ) as exc:
        logger.warning(
            "[DISCONNECT_EXCEPTION] Abrupt connection error from %s: %s",
            player_id,
            type(exc).__name__,
        )
        handle_disconnect(
            player_id,
            reason=type(exc).__name__,
            failed_sock=client_socket,
            allow_reconnect=True,
        )
    except OSError:
        pass


def main():
    """Initializes the TCP listener and runs the lobby + reconnect loop."""
    global game_state, points, last_loser

    args = parse_args()
    port = args.port

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((IP_ADDR, port))
    s.listen(4)
    s.settimeout(0.5)
    logger.info(
        "[SERVER] Tic-Tac-Toe Server listening on %s:%s (logging to %s)...",
        IP_ADDR,
        port,
        LOG_FILE,
    )

    try:
        while True:
            # Transition: INIT / CLEANUP -> WAITING_FOR_PLAYERS
            with game_lock:
                game_state = "WAITING_FOR_PLAYERS"
                points = {"player_1": 0, "player_2": 0}
                last_loser = None
                match_done_event.clear()

            logger.info(
                "[SERVER] State: WAITING_FOR_PLAYERS "
                "(Waiting for 2 players to connect...)"
            )

            # Accept 2 players for the match (reset cleanly if P1 drops early)
            while not match_done_event.is_set():
                with game_lock:
                    if len(clients) >= 2:
                        break

                try:
                    client_socket, client_address = s.accept()
                except (socket.timeout, TimeoutError):
                    continue

                with game_lock:
                    assigned_id = (
                        "player_1"
                        if "player_1" not in clients
                        else "player_2"
                    )
                    clients[assigned_id] = client_socket
                    client_buffers[assigned_id] = ""
                    player_status[assigned_id] = "CONNECTED"

                logger.info(
                    "[SERVER] Accepted connection from %s as %s",
                    client_address,
                    assigned_id,
                )

                thread = threading.Thread(
                    target=handle_client,
                    args=(client_socket, client_address, assigned_id),
                    daemon=True,
                )
                thread.start()

            if match_done_event.is_set():
                continue

            # Allow initial CONNECT packets to finish before GAME_START
            time.sleep(0.2)
            with game_lock:
                both_still_connected = (
                    len(clients) == 2 and not match_done_event.is_set()
                )

            if both_still_connected:
                start_assignment_phase()

                # Keep accepting incoming connections mid-match for reconnects
                while not match_done_event.is_set():
                    try:
                        new_sock, new_addr = s.accept()
                    except (socket.timeout, TimeoutError):
                        continue
                    threading.Thread(
                        target=handle_reconnect_attempt,
                        args=(new_sock, new_addr),
                        daemon=True,
                    ).start()

                logger.info(
                    "[SERVER] Match cleaned up. "
                    "Returning to WAITING_FOR_PLAYERS."
                )

    except KeyboardInterrupt:
        logger.info("[SERVER] Shutting down server...")
    finally:
        with game_lock:
            cleanup_session_locked()
        s.close()


if __name__ == "__main__":
    main()