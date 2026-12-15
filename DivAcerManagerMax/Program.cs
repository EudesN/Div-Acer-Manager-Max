using System;
using System.Runtime.InteropServices;
using Avalonia;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Threading;

namespace DivAcerManagerMax;

class Program
{
    // libc _exit(2): ends the process immediately, without running atexit handlers or
    // C/C++ static destructors.
    [DllImport("libc", EntryPoint = "_exit")]
    private static extern void NativeExit(int status);

    // Initialization code. Don't use any Avalonia, third-party APIs or any
    // SynchronizationContext-reliant code before AppMain is called: things aren't initialized
    // yet, and stuff might break.
    [STAThread]
    public static int Main(string[] args)
    {
        // Opt out of X11 session management (XSMP). With SESSION_MANAGER set (KDE/GNOME do),
        // Avalonia's X11 backend opens an ICE connection to the session manager and services it
        // from a thread-pool thread. On exit that thread can still be inside IceProcessMessages
        // while libc runs the atexit handlers, which segfaults in libICE (_IceTransRead).
        // DAMX doesn't need to be restored by the session manager, so drop the variable before
        // Avalonia initialises; libSM then never connects and no ICE thread exists.
        Environment.SetEnvironmentVariable("SESSION_MANAGER", null);

        // SIGTERM/SIGINT (logout, `kill`, systemd stopping the app scope): close through the
        // normal Avalonia shutdown so we still reach the clean exit below, instead of the
        // runtime's default handler, which calls exit() with every thread still running.
        using var sigterm = PosixSignalRegistration.Create(PosixSignal.SIGTERM, RequestShutdown);
        using var sigint = PosixSignalRegistration.Create(PosixSignal.SIGINT, RequestShutdown);

        var exitCode = BuildAvaloniaApp().StartWithClassicDesktopLifetime(args);

        // Leave without exit(). exit() runs Mesa's (libgallium) atexit destructors on this
        // thread while timer/thread-pool threads may still be allocating or talking to the
        // GL driver, which has crashed with SIGSEGV in libICE and in malloc. Everything that
        // matters is already done: windows are closed, timers stopped and the daemon
        // connection disposed in MainWindow.OnClosed. Only stdio needs flushing.
        if (OperatingSystem.IsLinux())
        {
            try
            {
                Console.Out.Flush();
                Console.Error.Flush();
            }
            catch
            {
                // nothing useful to do while exiting
            }

            NativeExit(exitCode);
        }

        return exitCode;
    }

    private static void RequestShutdown(PosixSignalContext context)
    {
        context.Cancel = true; // we handle it: don't let the runtime call exit()
        Dispatcher.UIThread.Post(() =>
        {
            if (Application.Current?.ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
                desktop.Shutdown();
        });
    }

    // Avalonia configuration, don't remove; also used by visual designer.
    public static AppBuilder BuildAvaloniaApp()
        => AppBuilder.Configure<App>()
            .UsePlatformDetect()
            .WithInterFont()
            .LogToTrace();
}
