using System;
using Avalonia;

namespace DivAcerManagerMax;

class Program
{
    // Initialization code. Don't use any Avalonia, third-party APIs or any
    // SynchronizationContext-reliant code before AppMain is called: things aren't initialized
    // yet, and stuff might break.
    [STAThread]
    public static void Main(string[] args)
    {
        // Opt out of X11 session management (XSMP). With SESSION_MANAGER set (KDE/GNOME do),
        // Avalonia's X11 backend opens an ICE connection to the session manager and services it
        // from a thread-pool thread. On exit that thread can still be inside IceProcessMessages
        // while libc runs the atexit handlers, which segfaults in libICE (_IceTransRead).
        // DAMX doesn't need to be restored by the session manager, so drop the variable before
        // Avalonia initialises; libSM then never connects and no ICE thread exists.
        Environment.SetEnvironmentVariable("SESSION_MANAGER", null);

        BuildAvaloniaApp().StartWithClassicDesktopLifetime(args);
    }

    // Avalonia configuration, don't remove; also used by visual designer.
    public static AppBuilder BuildAvaloniaApp()
        => AppBuilder.Configure<App>()
            .UsePlatformDetect()
            .WithInterFont()
            .LogToTrace();
}
