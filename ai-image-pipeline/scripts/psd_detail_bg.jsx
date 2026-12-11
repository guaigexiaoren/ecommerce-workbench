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

var params = readJson($.getenv("PSD_PARAMS"));
var doc = app.open(new File(params.template));
var missing = [];
for (var i = 0; i < params.hide.length; i++) {
    var layer = findLayer(doc.layers, params.hide[i]);
    if (layer) layer.visible = false;
    else missing.push(params.hide[i]);
}
var opts = new JPEGSaveOptions();
opts.quality = 12;
opts.embedColorProfile = true;
doc.saveAs(new File(params.out), opts, true, Extension.LOWERCASE);
doc.close(SaveOptions.DONOTSAVECHANGES);
missing.length ? ("MISSING:" + missing.join(",")) : "OK";
