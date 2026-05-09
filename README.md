# ViewShare

ViewShare is a modular Python collaboration system that allows several users to work together in a shared meeting environment. The project combines a signaling server, a desktop client, file/folder sharing, an editor, chat, media support, AI-assisted actions, and TLS-based secure communication.

The goal of the system is to provide a controlled collaborative workspace where a host can manage participants, shared resources, permissions, and AI-related actions during a session.

---

## Main Features

### Collaborative Meeting Workspace

ViewShare is built around meetings/rooms. A user can host a meeting and other users can connect to it through the client. The meeting is used as the central space for communication, file sharing, editing, and synchronization.

Main capabilities include:

- Creating or joining a meeting.
- Managing host and participant roles.
- Sharing files and folders between users.
- Editing shared files through the built-in editor.
- Sending and receiving real-time messages between participants.
- Supporting media-related functionality through the client media module.
- Using an AI agent to help analyze, edit, or generate project content.

---

## Secure Communication and Certificate Authority

The project includes TLS support and a local Certificate Authority system.

TLS is used as a security layer that provides three important security properties:

1. **Confidentiality** — the communication is encrypted so outside parties cannot read it easily.
2. **Authenticity** — the data received is the same data that was sent and was not changed on the way.
3. **Identity** — the client can verify that it is communicating with the intended server.

The archive contains a certificate generation utility:

```text
create_viewshare_ca.py
```

The project also includes a `certs/` directory with certificate-related files:

```text
certs/
├── server.crt.pem
├── server.key.pem
├── viewshare_ca.crt.pem
└── viewshare_ca.key.pem
```

The server can be run with TLS when certificates exist. The certificate authority file is used by the client to decide whether the server certificate is trusted.

The client should only show whether the CA is trusted or not. It does not need to expose the certificate file path to the user.

---

## Project Structure

```text
viewshare_modular_real/
├── certs/
│   ├── server.crt.pem
│   ├── server.key.pem
│   ├── viewshare_ca.crt.pem
│   └── viewshare_ca.key.pem
│
├── requirements.txt
├── run_client.py
├── run_server.py
├── viewshare.db
│
├── viewshare_client/
│   ├── __init__.py
│   ├── agent.py
│   ├── app.py
│   ├── dialogs.py
│   ├── editor.py
│   ├── main_window.py
│   ├── media.py
│   ├── mesh.py
│   ├── shared.py
│   └── create_viewshare_ca.py
│
└── viewshare_server/
    ├── __init__.py
    ├── app.py
    ├── db.py
    ├── shared.py
    └── ws_handlers.py
```

---

## Important Files

### Root Files

| File | Purpose |
|---|---|
| `run_server.py` | Starts the ViewShare server. |
| `run_client.py` | Starts the ViewShare desktop client. |
| `requirements.txt` | Lists the Python packages required by the project. |
| `create_viewshare_ca.py` | Creates the local Certificate Authority and server certificates used for TLS. |
| `viewshare.db` | Local database used by the server for persistent data. |

### Server Modules

| File | Purpose |
|---|---|
| `viewshare_server/app.py` | Main server application. Initializes and starts the server. |
| `viewshare_server/ws_handlers.py` | Handles incoming Socket messages and routes them according to message type. |
| `viewshare_server/db.py` | Database access layer. Handles saving, loading, and updating server-side data. |
| `viewshare_server/shared.py` | Shared constants, helper structures, and server-side utilities. |

### Client Modules

| File | Purpose |
|---|---|
| `viewshare_client/app.py` | Main client application entry point. |
| `viewshare_client/main_window.py` | Main graphical interface of the client. |
| `viewshare_client/dialogs.py` | Dialog windows used by the client, such as connection and meeting dialogs. |
| `viewshare_client/editor.py` | Built-in editor for working with shared files. |
| `viewshare_client/agent.py` | Client-side agent logic, including connection and AI-related operations. |
| `viewshare_client/mesh.py` | Handles peer/session communication logic and structured message transfer. |
| `viewshare_client/media.py` | Handles media-related client functionality. |
| `viewshare_client/shared.py` | Shared client-side constants, helpers, and data structures. |

---

## Installation

### 1. Clone or Extract the Project

Extract the project folder so the structure looks like this:

```text
viewshare_modular_real/
├── run_server.py
├── run_client.py
├── viewshare_client/
└── viewshare_server/
```

### 2. Create a Virtual Environment

On Windows:

```bash
python -m venv .venv
.venv\Scripts\activate
```

On macOS/Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

---

## Running the Server

From the project root folder:

```bash
python run_server.py
```

The server is responsible for:

- Accepting client connections.
- Routing Socket messages.
- Managing meeting/session state.
- Working with the database.
- Supporting secure communication when TLS is enabled.

Depending on the server configuration, it may run in one of two modes:

```text
Without TLS: ws://0.0.0.0:8080/ws
With TLS:    wss://0.0.0.0:8443/ws
```

For production or network use, TLS should be enabled.

---

## Running the Client

From the project root folder:

```bash
python run_client.py
```

The client opens the ViewShare graphical interface. From there, the user can connect to the server, create or join a meeting, share files, use the editor, communicate with other participants, and interact with the AI features.

---

## Certificate Setup

If the certificate files do not exist, generate them with:

```bash
python create_viewshare_ca.py
```

This creates the local CA and server certificate files inside the `certs/` folder.

Expected certificate files:

```text
certs/viewshare_ca.crt.pem
certs/viewshare_ca.key.pem
certs/server.crt.pem
certs/server.key.pem
```

The server uses the server certificate and private key. The client uses the CA certificate to verify whether the server certificate is trusted.

---

## Recommended Secure Run Flow

1. Generate the CA and server certificates if they do not already exist.
2. Start the server with TLS enabled.
3. Start the client.
4. Connect the client to the secure server address.
5. Confirm that the CA is trusted.
6. Create or join a meeting.

---

## How the System Works

### Basic Data Flow

```text
Client GUI
   ↓
Client logic / mesh / agent modules
   ↓
Structured Socket message
   ↓
ViewShare server
   ↓
Message handler and database layer
   ↓
Other connected clients
```

The client sends structured messages to the server. The server reads the message type, routes it to the correct handler, updates the database or session state when needed, and forwards the relevant information to other connected participants.

---

## AI Functionality

The project includes a client-side AI agent module. The AI part is intended to help users work inside the shared workspace by analyzing content, assisting with code or text, and supporting project-related actions.

A typical AI flow is:

```text
User action in GUI
   ↓
AI request prepared by the client
   ↓
Relevant workspace/context data collected
   ↓
AI model receives the request
   ↓
AI response is processed by the client
   ↓
Result is shown in the GUI or applied to files, depending on permissions
```

The AI should respect user permissions. For example, restricted users should not be able to apply global file changes without approval from the host.

---

## Permissions and Roles

ViewShare is designed around controlled collaboration. The host has more control over the meeting, while regular or restricted users may have limited permissions.

Possible responsibilities of the host include:

- Creating the meeting.
- Managing access to shared content.
- Approving restricted actions.
- Controlling shared workspace behavior.
- Managing trust and security decisions.

Restricted users should be able to work locally, but sensitive changes should require approval before affecting the shared workspace.

---

## Notes About File and Folder Sharing

The client contains editor and sharing-related modules. The expected behavior is that users can add shared files or folders to the meeting workspace and work on them collaboratively.

Recommended behavior for folder sharing:

- Allow multiple folders to be shared.
- Keep a clear shared workspace per meeting.
- Avoid silently replacing all shared content.
- Provide an explicit way to remove a shared folder.
- Keep each participant’s local changes separated when required by permissions.

---

## Troubleshooting

### Cannot connect to remote host SSL

Possible causes:

- The server is running without TLS, but the client is trying to connect with a secure address.
- The server is running on the wrong port.
- The CA certificate is missing or not trusted by the client.
- The server certificate was not generated correctly.
- A firewall is blocking the selected port.

Suggested checks:

```bash
python create_viewshare_ca.py
python run_server.py
python run_client.py
```

Then verify that the client is connecting to the same host and port printed by the server.

### Server starts without TLS

If the server prints a non-secure address, make sure the certificate files exist in the `certs/` directory and start the server using the secure/TLS configuration supported by the project.

### Certificate files are missing

Run:

```bash
python create_viewshare_ca.py
```

Then restart the server.

### Client says CA is not trusted

Regenerate the CA and server certificates, restart the server, and reconnect from the client. Make sure the client is using the matching CA certificate for the server certificate.

---

## Development Notes

This project is modular. Server logic is separated from client logic, and each major responsibility has its own file.

Recommended future improvements:

- Add clearer command-line options for TLS and port selection.
- Add automatic certificate generation if missing.
- Improve client error messages for TLS/CA problems.
- Add structured documentation for every Socket message type.
- Add a clear permissions table for host, co-host, regular user, and restricted user.
- Add diagrams for the full system architecture and data flow.
- Add tests for connection, certificate validation, message routing, and file synchronization.

---

## Project Status

ViewShare is an active modular project. The current archive already includes the main server, client, database, certificate, media, editor, and AI-related modules. Some behavior may depend on the current implementation details inside the source files and the selected runtime configuration.

