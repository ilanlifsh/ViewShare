from .shared import *
from .dialogs import LobbyWindow
from .main_window import MainWindow


def main():
    """
    Application entry point for the ViewShare client.

    This function creates the Qt application, connects it to the asyncio event loop,
    opens the lobby screen, and switches to the main meeting window when the user
    starts or joins a meeting.
    """

    # Create the Qt application object.
    # QApplication manages the GUI event loop, widgets, windows, and user input.
    app = QApplication([])

    # Apply the global ViewShare theme that is imported from shared.py.
    # This keeps the lobby and main window visually consistent.
    app.setStyleSheet(THEME)

    # Set the application name shown by the operating system/window manager.
    app.setApplicationName("ViewShare")

    # Create a qasync event loop so Qt GUI events and asyncio network tasks
    # can run together in the same application.
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    # Create and display the lobby window.
    # The lobby is the first screen the user sees before creating or joining a room.
    lobby = LobbyWindow()
    lobby.show()

    def start(ws, room, dn, mpw, token, create):
        """
        Open the main meeting window after the lobby emits start_meeting.

        Parameters are passed from the lobby:
        - ws: signaling server/socket address
        - room: meeting/room name
        - dn: display name of the user
        - mpw: meeting password
        - token: authentication/session token
        - create: whether this user is creating the meeting
        """

        # Create the main ViewShare meeting window using the connection details
        # collected in the lobby screen.
        mw = MainWindow(ws, room, dn, mpw, token, create)

        # When the main window asks to return to the lobby, show the lobby again
        # and bring it to the front so the user can start/join another meeting.
        mw.return_to_lobby.connect(
            lambda: (lobby.show(), lobby.raise_(), lobby.activateWindow())
        )

        # Show the main meeting interface and hide the lobby while the meeting is open.
        mw.show()
        lobby.hide()

    # Connect the lobby signal to the function that opens the main meeting window.
    lobby.start_meeting.connect(start)

    # Start the combined Qt + asyncio event loop and keep the app running
    # until the user closes it.
    with loop:
        loop.run_forever()


# Run the application only when this file is executed directly.
# This prevents the GUI from launching automatically if the module is imported.
if __name__ == "__main__":
    main()
