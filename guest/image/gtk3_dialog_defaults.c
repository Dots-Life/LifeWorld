/*
 * GTK3 module fixing GtkFileChooserDialog default-response when an application
 * (such as Chromium 156's SelectFileDialogLinuxGtk) registers its affirmative
 * Open/Save button with response_id 0 instead of GTK_RESPONSE_ACCEPT (-3),
 * causing GTK 3.24 to leave Cancel (-6) as the default button so pressing
 * Return cancels the file chooser instead of accepting it.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stddef.h>
#include <stdint.h>

typedef unsigned long GType;
typedef unsigned int guint;
typedef int gint;
typedef int gboolean;
typedef char gchar;
typedef void *gpointer;
typedef struct _GValue { GType g_type; uint64_t data[2]; } GValue;
typedef struct _GSignalInvocationHint { guint signal_id; guint detail; guint run_type; } GSignalInvocationHint;
typedef gboolean (*GSignalEmissionHook)(GSignalInvocationHint *ihint, guint n_param_values, const GValue *param_values, gpointer data);
typedef gboolean (*GSourceFunc)(gpointer user_data);

static GType (*p_gtk_widget_get_type)(void);
static GType (*p_gtk_file_chooser_dialog_get_type)(void);
static gpointer (*p_g_type_class_ref)(GType);
static gboolean (*p_g_type_check_instance_is_a)(gpointer, GType);
static gpointer (*p_g_value_get_object)(const GValue *);
static gpointer (*p_g_object_ref)(gpointer);
static void (*p_g_object_unref)(gpointer);
static guint (*p_g_signal_lookup)(const gchar *, GType);
static unsigned long (*p_g_signal_add_emission_hook)(guint, guint, GSignalEmissionHook, gpointer, gpointer);
static guint (*p_g_idle_add)(GSourceFunc, gpointer);
static gpointer (*p_gtk_dialog_get_widget_for_response)(gpointer, gint);
static void (*p_gtk_dialog_set_default_response)(gpointer, gint);
static void (*p_gtk_widget_set_can_default)(gpointer, gboolean);
static gpointer (*p_gtk_widget_get_style_context)(gpointer);
static void (*p_gtk_style_context_add_class)(gpointer, const gchar *);
static void (*p_gtk_style_context_remove_class)(gpointer, const gchar *);

#define GTK_RESPONSE_ACCEPT (-3)
#define GTK_RESPONSE_OK     (-5)
#define GTK_RESPONSE_CANCEL (-6)

static gboolean hook_installed = 0;

const gchar *g_module_check_init(gpointer module) {
    void *gmod = dlopen("libgmodule-2.0.so.0", RTLD_NOLOAD | RTLD_LAZY);
    if (gmod) {
        void (*make_resident)(gpointer) = NULL;
        *(void **)(&make_resident) = dlsym(gmod, "g_module_make_resident");
        if (make_resident) {
            make_resident(module);
        }
    }
    return NULL;
}

static gboolean fix_dialog_idle(gpointer user_data) {
    static const gint accept_candidates[] = { GTK_RESPONSE_ACCEPT, GTK_RESPONSE_OK, 0 };
    gpointer dialog = user_data;
    gpointer cancel_btn = p_gtk_dialog_get_widget_for_response(dialog, GTK_RESPONSE_CANCEL);
    gpointer accept_btn = NULL;
    gint accept_id = GTK_RESPONSE_ACCEPT;
    for (size_t i = 0; i < sizeof(accept_candidates) / sizeof(accept_candidates[0]); ++i) {
        gpointer candidate = p_gtk_dialog_get_widget_for_response(dialog, accept_candidates[i]);
        if (candidate && candidate != cancel_btn) {
            accept_btn = candidate;
            accept_id = accept_candidates[i];
            break;
        }
    }
    if (accept_btn) {
        if (cancel_btn) {
            gpointer ctx = p_gtk_widget_get_style_context(cancel_btn);
            if (ctx) {
                p_gtk_style_context_remove_class(ctx, "suggested-action");
            }
        }
        p_gtk_widget_set_can_default(accept_btn, 1);
        gpointer actx = p_gtk_widget_get_style_context(accept_btn);
        if (actx) {
            p_gtk_style_context_add_class(actx, "suggested-action");
        }
        p_gtk_dialog_set_default_response(dialog, accept_id);
    }
    p_g_object_unref(dialog);
    return 0;
}

static gboolean on_widget_map(GSignalInvocationHint *ihint,
                              guint n_param_values,
                              const GValue *param_values,
                              gpointer data) {
    (void)ihint;
    (void)data;
    if (n_param_values < 1) {
        return 1;
    }
    gpointer widget = p_g_value_get_object(&param_values[0]);
    if (widget && p_g_type_check_instance_is_a(widget, p_gtk_file_chooser_dialog_get_type())) {
        p_g_object_ref(widget);
        p_g_idle_add(fix_dialog_idle, widget);
    }
    return 1;
}

#define RESOLVE(handle, sym) do { \
    *(void **)(&p_##sym) = dlsym((handle), #sym); \
    if (!p_##sym) return; \
} while (0)

void gtk_module_init(gint *argc, gchar ***argv) {
    (void)argc;
    (void)argv;
    if (hook_installed) {
        return;
    }
    void *gtk = dlopen("libgtk-3.so.0", RTLD_NOLOAD | RTLD_LAZY);
    void *gobj = dlopen("libgobject-2.0.so.0", RTLD_NOLOAD | RTLD_LAZY);
    void *glib = dlopen("libglib-2.0.so.0", RTLD_NOLOAD | RTLD_LAZY);
    if (!gtk || !gobj || !glib) {
        return;
    }
    RESOLVE(gtk, gtk_widget_get_type);
    RESOLVE(gtk, gtk_file_chooser_dialog_get_type);
    RESOLVE(gtk, gtk_dialog_get_widget_for_response);
    RESOLVE(gtk, gtk_dialog_set_default_response);
    RESOLVE(gtk, gtk_widget_set_can_default);
    RESOLVE(gtk, gtk_widget_get_style_context);
    RESOLVE(gtk, gtk_style_context_add_class);
    RESOLVE(gtk, gtk_style_context_remove_class);
    RESOLVE(gobj, g_type_class_ref);
    RESOLVE(gobj, g_type_check_instance_is_a);
    RESOLVE(gobj, g_value_get_object);
    RESOLVE(gobj, g_object_ref);
    RESOLVE(gobj, g_object_unref);
    RESOLVE(gobj, g_signal_lookup);
    RESOLVE(gobj, g_signal_add_emission_hook);
    RESOLVE(glib, g_idle_add);

    GType widget_type = p_gtk_widget_get_type();
    p_g_type_class_ref(widget_type);
    guint map_id = p_g_signal_lookup("map", widget_type);
    if (map_id) {
        p_g_signal_add_emission_hook(map_id, 0, on_widget_map, NULL, NULL);
        hook_installed = 1;
    }
}
