#target photoshop
app.displayDialogs = DialogModes.NO;

function readJson(path) {
    var f = new File(path);
    f.encoding = "UTF-8";
    f.open("r");
    var text = f.read();
    f.close();
    return eval("(" + text + ")");
}

function saveAsPSB(file, asCopy, dialog) {
    var s2t = function (s) { return app.stringIDToTypeID(s); };
    var d = new ActionDescriptor();
    var d2 = new ActionDescriptor();
    d.putObject(s2t("as"), s2t("largeDocumentFormat"), d2);
    d.putPath(s2t("in"), file);
    d.putBoolean(s2t("copy"), asCopy);
    d.putBoolean(s2t("lowerCase"), true);
    executeAction(s2t("save"), d, dialog);
}

function findLayer(layers, name) {
    for (var i = 0; i < layers.length; i++) {
        var l = layers[i];
        if (l.name == name) return l;
        if (l.typename == "LayerSet") {
            var found = findLayer(l.layers, name);
            if (found) return found;
        }
    }
    return null;
}

function findArtLayer(layers, name) {
    for (var i = 0; i < layers.length; i++) {
        var l = layers[i];
        if (l.typename == "ArtLayer" && l.name == name) return l;
        if (l.typename == "LayerSet") {
            var found = findArtLayer(l.layers, name);
            if (found) return found;
        }
    }
    return null;
}

function removeSolidPlaceholders(layers, name) {
    for (var i = layers.length - 1; i >= 0; i--) {
        var l = layers[i];
        if (l.typename == "LayerSet") {
            removeSolidPlaceholders(l.layers, name);
        } else if (l.name == name && l.kind == LayerKind.SOLIDFILL) {
            l.remove();
        }
    }
}

function shiftLayers(layers, limit, dy) {
    for (var i = 0; i < layers.length; i++) {
        var l = layers[i];
        if (l.typename == "LayerSet") {
            // Group bounds are often 0; recurse to the real layers.
            shiftLayers(l.layers, limit, dy);
        } else {
            try {
                var b = l.bounds;
                if (b && b[1].as("px") >= limit) l.translate(0, dy);
            } catch (e) {}
        }
    }
}

function extendCanvas(doc, extend) {
    if (!extend || !extend.dy || extend.dy <= 0) return;
    var oldH = doc.height.as("px");
    var w = doc.width.as("px");
    doc.resizeCanvas(w, oldH + extend.dy, AnchorPosition.TOPCENTER);
    shiftLayers(doc.layers, extend.y, extend.dy);

    var color = new SolidColor();
    color.rgb.hexValue = "FFFFFF";
    doc.selection.select([[0, oldH], [w, oldH], [w, oldH + extend.dy], [0, oldH + extend.dy]]);
    if (doc.backgroundLayer) {
        doc.activeLayer = doc.backgroundLayer;
        doc.selection.fill(color);
    } else {
        var fill = doc.artLayers.add();
        fill.name = "__extend_bg";
        doc.selection.fill(color);
        var layers = doc.layers;
        if (layers.length > 1) {
            fill.move(layers[layers.length - 1], ElementPlacement.PLACEBEFORE);
        }
    }
    doc.selection.deselect();
}

function findTextLayerByPrefix(layers, prefix) {
    for (var i = 0; i < layers.length; i++) {
        var l = layers[i];
        if (l.typename == "ArtLayer" && l.kind == LayerKind.TEXT &&
            l.name.indexOf(prefix) == 0) {
            return l;
        }
        if (l.typename == "LayerSet") {
            var found = findTextLayerByPrefix(l.layers, prefix);
            if (found) return found;
        }
    }
    return null;
}

function findLongestTextInGroup(layers, name) {
    var group = findLayer(layers, name);
    if (!group || group.typename != "LayerSet") return null;
    var best = null;
    var bestLen = -1;
    function walk(ls) {
        for (var i = 0; i < ls.length; i++) {
            var l = ls[i];
            if (l.typename == "ArtLayer" && l.kind == LayerKind.TEXT) {
                var len = String(l.textItem.contents).length;
                if (len > bestLen) { bestLen = len; best = l; }
            } else if (l.typename == "LayerSet") {
                walk(l.layers);
            }
        }
    }
    walk(group.layers);
    return best;
}

var params = readJson($.getenv("PSD_PARAMS"));
var doc = app.open(new File(params.template));
extendCanvas(doc, params.extend);

for (var i = 0; i < params.hide.length; i++) {
    var ph = findLayer(doc.layers, params.hide[i]);
    if (ph) ph.visible = false;
}

var errors = [];
for (var k = 0; k < params.moves.length; k++) {
    var mv = params.moves[k];
    var ml = findLayer(doc.layers, mv.name);
    if (ml) ml.translate(0, -mv.dy);
    else errors.push("move missing: " + mv.name);
}
for (var j = 0; j < params.items.length; j++) {
    var item = params.items[j];
    var group = findLayer(doc.layers, item.group);
    removeSolidPlaceholders(doc.layers, item.name);
    var imgDoc = app.open(new File(item.image));
    var layer = imgDoc.activeLayer.duplicate(doc, ElementPlacement.PLACEATBEGINNING);
    imgDoc.close(SaveOptions.DONOTSAVECHANGES);
    layer.name = item.name;
    if (group) {
        layer.move(group, ElementPlacement.INSIDE);
    } else {
        errors.push("group missing: " + item.group);
    }
    var b = layer.bounds;
    var cw = b[2].as("px") - b[0].as("px");
    var ch = b[3].as("px") - b[1].as("px");
    if (Math.abs(cw - item.w) > 1 || Math.abs(ch - item.h) > 1) {
        layer.resize((item.w / cw) * 100, (item.h / ch) * 100, AnchorPosition.TOPLEFT);
    }
    var nb = layer.bounds;
    layer.translate(item.x - nb[0].as("px"), item.y - nb[1].as("px"));
}

if (params.texts) {
    for (var t = 0; t < params.texts.length; t++) {
        var tx = params.texts[t];
        var tl = tx.name ? findArtLayer(doc.layers, tx.name) : null;
        if (!tl && tx.group) tl = findLongestTextInGroup(doc.layers, tx.group);
        if (!tl && tx.prefix) tl = findTextLayerByPrefix(doc.layers, tx.prefix);
        if (!tl) {
            errors.push("text missing: " + (tx.name || tx.prefix));
            continue;
        }
        if (tx.box) {
            // The template text layer may carry a transform; build a fresh paragraph layer.
            var nl = doc.artLayers.add();
            nl.kind = LayerKind.TEXT;
            nl.name = "Product Copy";
            var nt = nl.textItem;
            nt.kind = TextType.PARAGRAPHTEXT;
            nt.position = [UnitValue(tx.box[0], "px"), UnitValue(tx.box[1], "px")];
            nt.width = UnitValue(tx.box[2], "px");
            nt.height = UnitValue(tx.box[3], "px");
            if (tx.justify == "center") nt.justification = Justification.CENTER;
            nt.contents = String(tx.text).replace(/\n/g, "\r");
            if (tx.font) {
                try {
                    nt.font = tx.font;
                } catch (e) {
                    errors.push("font missing: " + tx.font);
                }
            }
            if (tx.size) nt.size = tx.size;
            var textGroup = tx.group ? findLayer(doc.layers, tx.group) : null;
            if (textGroup) nl.move(textGroup, ElementPlacement.INSIDE);
            else errors.push("group missing: " + tx.group);
            tl.remove();
            continue;
        }
        if (tl.kind != LayerKind.TEXT) {
            errors.push("not text: " + (tx.name || tx.prefix));
            continue;
        }
        tl.textItem.contents = String(tx.text).replace(/\n/g, "\r");
        if (tx.font) {
            try {
                tl.textItem.font = tx.font;
            } catch (e) {
                errors.push("font missing: " + tx.font);
            }
        }
        if (tx.size) tl.textItem.size = tx.size;
    }
}

if (params.crop_height && params.crop_height < doc.height.as("px")) {
    doc.crop([0, 0, doc.width.as("px"), params.crop_height]);
}

var psdOpts = new PhotoshopSaveOptions();
psdOpts.layers = true;
psdOpts.embedColorProfile = true;
if (/\.psb$/i.test(params.out_psd)) {
    saveAsPSB(new File(params.out_psd), true, DialogModes.NO);
} else {
    doc.saveAs(new File(params.out_psd), psdOpts, true, Extension.LOWERCASE);
}

if (params.out_jpg) {
    var jpgOpts = new JPEGSaveOptions();
    jpgOpts.quality = 12;
    jpgOpts.embedColorProfile = true;
    doc.saveAs(new File(params.out_jpg), jpgOpts, true, Extension.LOWERCASE);
}

doc.close(SaveOptions.DONOTSAVECHANGES);
errors.length ? ("ERRORS:" + errors.join(";")) : "OK";
