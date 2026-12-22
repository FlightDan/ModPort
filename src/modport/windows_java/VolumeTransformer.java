package modport.windows;

import java.lang.instrument.ClassFileTransformer;
import java.lang.instrument.Instrumentation;
import java.security.ProtectionDomain;
import org.objectweb.asm.ClassReader;
import org.objectweb.asm.ClassVisitor;
import org.objectweb.asm.ClassWriter;
import org.objectweb.asm.Label;
import org.objectweb.asm.MethodVisitor;
import static org.objectweb.asm.Opcodes.*;

/** Adapt JDK metadata queries. All file operations still use the AppContainer token. */
public final class VolumeTransformer implements ClassFileTransformer {
    private static final String LINKS = "sun/nio/fs/WindowsLinkSupport";
    private static final String PATH = "sun/nio/fs/WindowsPath";
    private static final String DENIED = "java/nio/file/AccessDeniedException";
    private static final String DISPATCHER = "sun/nio/fs/WindowsNativeDispatcher";
    private static final String INFO = DISPATCHER + "$VolumeInformation";
    private static final String WINDOWS_ERROR = "sun/nio/fs/WindowsException";
    private final Class<?> fs;
    private final Class<?> links;
    private final Class<?> dispatcher;
    private final String[][] volumes;
    private boolean volumeApplied;
    private boolean pathApplied;
    private boolean infoApplied;

    private VolumeTransformer(Class<?> fs, String limits) throws ReflectiveOperationException {
        this.fs = fs;
        links = Class.forName(LINKS.replace('/', '.'), false, null);
        dispatcher = Class.forName(DISPATCHER.replace('/', '.'), false, null);
        Class<?> path = Class.forName(PATH.replace('/', '.'), false, null);
        links.getDeclaredMethod("getFinalPath", path);
        String[] entries = limits.split(",", -1);
        volumes = new String[entries.length][];
        for (int i = 0; i < entries.length; i++) {
            if (!entries[i].matches("[A-Z]:[1-9][0-9]{0,4}:[0-9a-f]{8}:[A-Za-z0-9_.-]{1,64}"))
                throw new IllegalArgumentException("Invalid volume metadata");
            volumes[i] = entries[i].split(":");
            if (Integer.parseInt(volumes[i][1]) > 65535)
                throw new IllegalArgumentException("Invalid filename component limit");
        }
    }

    public static void install(Instrumentation inst, Class<?> fs, String limits) throws Exception {
        VolumeTransformer transformer = new VolumeTransformer(fs, limits);
        inst.addTransformer(transformer, true);
        try {
            inst.retransformClasses(fs, transformer.links, transformer.dispatcher);
            if (!transformer.volumeApplied || !transformer.pathApplied || !transformer.infoApplied)
                throw new IllegalStateException("Unsupported Windows filesystem implementation");
        } finally {
            inst.removeTransformer(transformer);
        }
    }

    @Override
    public byte[] transform(ClassLoader loader, String name, Class<?> type, ProtectionDomain domain,
                            byte[] original) {
        if (type != fs && type != links && type != dispatcher) return null;
        ClassReader reader = new ClassReader(original);
        // Only nestmates (JDK 11+) can populate the private VolumeInformation fields.
        if (type == dispatcher && reader.readUnsignedShort(6) < V11) {
            infoApplied = true;
            return null;
        }
        ClassWriter writer = new ClassWriter(reader, ClassWriter.COMPUTE_MAXS);
        boolean[] matched = {false};
        reader.accept(new ClassVisitor(ASM9, writer) {
            @Override
            public MethodVisitor visitMethod(int flags, String method, String desc, String sig, String[] ex) {
                MethodVisitor mv = super.visitMethod(flags, method, desc, sig, ex);
                if (type == dispatcher && method.equals("GetVolumeInformation")
                        && desc.equals("(Ljava/lang/String;)L" + INFO + ";") && (flags & ACC_STATIC) != 0) {
                    matched[0] = true;
                    return volumeFallback(mv);
                }
                if (type == links && method.equals("getRealPath")
                        && desc.equals("(L" + PATH + ";Z)Ljava/lang/String;") && (flags & ACC_STATIC) != 0) {
                    matched[0] = true;
                    return realPathFallback(mv);
                }
                if (type != fs || !method.equals("getNameMax") || !desc.equals("(Ljava/lang/String;)I")
                        || (flags & (ACC_STATIC | ACC_NATIVE | ACC_ABSTRACT)) != 0) return mv;
                return new MethodVisitor(ASM9, mv) {
                    @Override
                    public void visitCode() {
                        super.visitCode();
                        // Leave null, relative, UNC and unknown drives on the original JDK path.
                        Label originalCode = new Label();
                        visitVarInsn(ALOAD, 1);
                        visitJumpInsn(IFNULL, originalCode);
                        for (String[] entry : volumes) {
                            Label next = new Label();
                            visitVarInsn(ALOAD, 1);
                            visitInsn(ICONST_1);
                            visitInsn(ICONST_0);
                            visitLdcInsn(entry[0] + ":\\");
                            visitInsn(ICONST_0);
                            visitInsn(ICONST_3);
                            visitMethodInsn(INVOKEVIRTUAL, "java/lang/String", "regionMatches",
                                            "(ZILjava/lang/String;II)Z", false);
                            visitJumpInsn(IFEQ, next);
                            visitLdcInsn(Integer.parseInt(entry[1]));
                            visitInsn(IRETURN);
                            visitLabel(next);
                            visitFrame(F_SAME, 0, null, 0, null);
                        }
                        visitLabel(originalCode);
                        matched[0] = true;
                    }
                };
            }
        }, 0);
        byte[] result = writer.toByteArray();
        if (type == fs) volumeApplied = matched[0];
        else if (type == dispatcher) infoApplied = matched[0];
        else pathApplied = matched[0];
        return result;
    }

    // ZipFS calls Files.isWritable, which checks the ACL, DOS attributes,
    // then the volume's read-only flag. Keep all three checks intact. Only
    // recover ERROR_ACCESS_DENIED on an exact, known volume root. Preserve
    // the original exception for nested volumes and other native errors.
    private MethodVisitor volumeFallback(MethodVisitor mv) {
        return new MethodVisitor(ASM9, mv) {
            final Label start = new Label();

            @Override
            public void visitCode() {
                super.visitCode();
                visitLabel(start);
            }

            @Override
            public void visitMaxs(int stack, int locals) {
                Label handler = new Label();
                Label rethrow = new Label();
                visitTryCatchBlock(start, handler, handler, WINDOWS_ERROR);
                visitLabel(handler);
                visitFrame(F_FULL, 1, new Object[]{"java/lang/String"}, 1, new Object[]{WINDOWS_ERROR});
                visitInsn(DUP);
                visitMethodInsn(INVOKEVIRTUAL, WINDOWS_ERROR, "lastError", "()I", false);
                visitInsn(ICONST_5);
                visitJumpInsn(IF_ICMPNE, rethrow);
                for (String[] volume : volumes) {
                    Label next = new Label();
                    visitLdcInsn(volume[0] + ":\\");
                    visitVarInsn(ALOAD, 0);
                    visitMethodInsn(INVOKEVIRTUAL, "java/lang/String", "equalsIgnoreCase",
                                    "(Ljava/lang/String;)Z", false);
                    visitJumpInsn(IFEQ, next);
                    visitInsn(POP);
                    visitTypeInsn(NEW, INFO);
                    visitInsn(DUP);
                    visitMethodInsn(INVOKESPECIAL, INFO, "<init>", "()V", false);
                    visitInsn(DUP);
                    visitLdcInsn(volume[3]);
                    visitFieldInsn(PUTFIELD, INFO, "fileSystemName", "Ljava/lang/String;");
                    visitInsn(DUP);
                    visitLdcInsn(Integer.parseUnsignedInt(volume[2], 16));
                    visitFieldInsn(PUTFIELD, INFO, "flags", "I");
                    // Leave identifiers redacted (empty label, default zero serial).
                    visitInsn(DUP);
                    visitLdcInsn("");
                    visitFieldInsn(PUTFIELD, INFO, "volumeName", "Ljava/lang/String;");
                    visitInsn(ARETURN);
                    visitLabel(next);
                    visitFrame(F_SAME1, 0, null, 1, new Object[]{WINDOWS_ERROR});
                }
                visitLabel(rethrow);
                visitInsn(ATHROW);
                super.visitMaxs(stack, locals);
            }
        };
    }

    // The JDK enumerates every ancestor with FindFirstFile. A sandbox can
    // open a mounted file while having no directory-list access above it.
    // After (and only after) access denial, ask the JDK for the real path
    // of a handle it opens itself. Never replace a denied path with a string
    // approximation or follow a link when NOFOLLOW_LINKS was requested.
    private static MethodVisitor realPathFallback(MethodVisitor mv) {
        return new MethodVisitor(ASM9, mv) {
            final Label start = new Label();

            @Override
            public void visitCode() {
                super.visitCode();
                visitLabel(start);
            }

            @Override
            public void visitMaxs(int stack, int locals) {
                Label handler = new Label();
                Label rethrow = new Label();
                visitTryCatchBlock(start, handler, handler, DENIED);
                visitLabel(handler);
                visitFrame(F_FULL, 2, new Object[]{PATH, INTEGER}, 1, new Object[]{DENIED});
                visitVarInsn(ILOAD, 1);
                visitJumpInsn(IFEQ, rethrow);
                visitVarInsn(ALOAD, 0);
                visitMethodInsn(INVOKESTATIC, LINKS, "getFinalPath",
                                "(L" + PATH + ";)Ljava/lang/String;", false);
                visitInsn(DUP);
                Label resolved = new Label();
                visitJumpInsn(IFNONNULL, resolved);
                visitInsn(POP);
                visitLabel(rethrow);
                visitFrame(F_SAME1, 0, null, 1, new Object[]{DENIED});
                visitInsn(ATHROW);
                visitLabel(resolved);
                visitFrame(F_FULL, 2, new Object[]{PATH, INTEGER}, 2, new Object[]{DENIED, "java/lang/String"});
                visitInsn(ARETURN);
                super.visitMaxs(stack, locals);
            }
        };
    }
}
