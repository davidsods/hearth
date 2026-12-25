#import <Foundation/Foundation.h>
#include <CommonCrypto/CommonDigest.h>
#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <sys/stat.h>
#include <wchar.h>

static NSDictionary *json(NSData *data) {
    id value = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
    return [value isKindOfClass:[NSDictionary class]] ? value : nil;
}

static int fail(const char *message) {
    fprintf(stderr, "HearthNBHost: %s\n", message);
    return 1;
}

static int check_release(NSString *contents, NSString *bundle, const char *runtime_path) {
    NSDictionary *info = [NSDictionary dictionaryWithContentsOfFile:
        [contents stringByAppendingPathComponent:@"Info.plist"]];
    NSData *manifest = [NSData dataWithContentsOfFile:[bundle stringByAppendingPathComponent:@"manifest.json"]];
    NSString *version = info[@"CFBundleShortVersionString"], *build = info[@"CFBundleVersion"];
    NSString *wheel = json(manifest)[@"hearth_nb_wheel_sha256"];
    if (![version isKindOfClass:[NSString class]] || ![build isKindOfClass:[NSString class]] ||
        ![wheel isKindOfClass:[NSString class]] || wheel.length != 64 || manifest.length > UINT32_MAX)
        return fail("invalid bundle release identity in Info.plist or manifest.json");
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(manifest.bytes, (CC_LONG)manifest.length, digest);
    NSString *release = [NSString stringWithFormat:@"%@-%@-%02x%02x%02x%02x", version, build,
                         digest[0], digest[1], digest[2], digest[3]];
    char resolved[PATH_MAX];
    NSString *runtime = @(runtime_path), *parent = runtime.stringByDeletingLastPathComponent;
    NSString *stampPath = [runtime stringByAppendingPathComponent:@"release.json"];
    struct stat st;
    if (!runtime.isAbsolutePath || lstat(runtime_path, &st) || !S_ISDIR(st.st_mode) ||
        lstat(parent.fileSystemRepresentation, &st) || !S_ISDIR(st.st_mode) ||
        !realpath(runtime_path, resolved) || strcmp(runtime_path, resolved))
        return fail("release identity mismatch (runtime and releases must be canonical directories)");
    if (lstat(stampPath.fileSystemRepresentation, &st) || !S_ISREG(st.st_mode))
        return fail("missing or malformed release.json (expected a regular file)");
    const char *expected = getenv("HEARTH_RELEASE_ID");
    NSDictionary *stamp = json([NSData dataWithContentsOfFile:stampPath]);
    if (!stamp) return fail("missing or malformed release.json");
    if (!expected || ![release isEqualToString:@(expected)] ||
        ![runtime.lastPathComponent isEqualToString:release] ||
        ![parent.lastPathComponent isEqualToString:@"releases"] ||
        ![release isEqual:stamp[@"release_id"]] || ![version isEqual:stamp[@"bundle_short_version"]] ||
        ![build isEqual:stamp[@"bundle_version"]] || ![wheel isEqual:stamp[@"hearth_nb_wheel_sha256"]] ||
        ![runtime isEqual:stamp[@"runtime_dir"]])
        return fail("release identity mismatch (release.json, Info.plist, manifest.json or HEARTH_RELEASE_ID)");
    return 0;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        const char *command = argc == 3 ? argv[2] : "telegram";
        bool check = argc == 3 && strcmp(command, "--check") == 0;
        // Maintenance loads the sealed Python without relying on install metadata.
        bool keychain = argc == 3 && !strcmp(argv[1], "keychain") &&
            (!strcmp(command, "list-items") || !strcmp(command, "purge-data-protection"));
        if (argc != 2 && !(argc == 3 && (keychain || check || !strcmp(command, "doctor") ||
                                        !strcmp(command, "status") || !strcmp(command, "index-clear"))))
            return fail("expected a release runtime directory or keychain maintenance command");
        char image[PATH_MAX], resolved[PATH_MAX];
        uint32_t size = sizeof(image);
        if (_NSGetExecutablePath(image, &size) || !realpath(image, resolved))
            return fail("cannot locate host executable");
        NSString *contents = @(resolved);
        for (int i = 0; i < 5; ++i) contents = contents.stringByDeletingLastPathComponent;
        NSString *bundle = [contents stringByAppendingPathComponent:@"Resources/hearth-nb"];
        if (!keychain) {
            int status = check_release(contents, bundle, argv[1]);
            if (status || check) return status;
        }

#if defined(__arm64__)
        NSString *home = [bundle stringByAppendingPathComponent:@"python-arm64"];
#else
        NSString *home = [bundle stringByAppendingPathComponent:@"python-x86_64"];
#endif
        // Load only the Python and packages sealed inside Hearth.app.
        unsetenv("__PYVENV_LAUNCHER__");
        unsetenv("PYTHONHOME");
        unsetenv("PYTHONPATH");
        void *python = dlopen([home stringByAppendingPathComponent:@"lib/libpython3.12.dylib"].fileSystemRepresentation,
                              RTLD_NOW | RTLD_GLOBAL);
        if (!python) return fail(dlerror());
        int (*run)(int, char **) = dlsym(python, "Py_BytesMain");
        wchar_t *(*decode)(const char *, size_t *) = dlsym(python, "Py_DecodeLocale");
        void (*set_home)(const wchar_t *) = dlsym(python, "Py_SetPythonHome");
        if (!run || !decode || !set_home) return fail("bundled libpython is missing embedding symbols");
        wchar_t *python_home = decode(home.fileSystemRepresentation, NULL);
        if (!python_home) return fail("cannot decode bundled Python path");
        set_home(python_home);
        char *args[] = {(char *)[home stringByAppendingPathComponent:@"bin/python3"].fileSystemRepresentation,
                        "-I", "-B", "-u", "-m", "hearth_nb", (char *)(keychain ? "keychain" : command),
                        keychain ? argv[2] : NULL, NULL};
        return run(keychain ? 8 : 7, args);
    }
}
