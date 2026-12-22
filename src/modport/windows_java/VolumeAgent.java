package modport.windows;

import java.lang.instrument.Instrumentation;
import java.net.URL;
import java.net.URLClassLoader;

/** Entry point for sandbox JVMs only. Do not put ASM on the project's class path. */
public final class VolumeAgent {
    public static void premain(String limits, Instrumentation instrumentation) throws Exception {
        if (!System.getProperty("os.name").startsWith("Windows")) return;
        Class<?> fs = Class.forName("java.io.WinNTFileSystem", false, null);
        try {
            fs.getDeclaredMethod("getNameMax", String.class);
        } catch (NoSuchMethodException olderJdk) {
            return;
        }
        URL jar = VolumeAgent.class.getProtectionDomain().getCodeSource().getLocation();
        URL privateClasses = new URL("jar:" + jar.toExternalForm() + "!/META-INF/modport/");
        try (URLClassLoader loader = new URLClassLoader(new URL[]{privateClasses}, null)) {
            loader.loadClass("modport.windows.VolumeTransformer")
                .getMethod("install", Instrumentation.class, Class.class, String.class)
                .invoke(null, instrumentation, fs, limits);
        }
    }
}
