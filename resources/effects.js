(function () {
    var effects = {
        snow: {
            script: 'tsparticles/tsparticles.preset.snow.bundle.min.js',
            start: function () {
                return loadSnowPreset(tsParticles).then(function () {
                    return tsParticles.load({
                        id: 'site-effect',
                        options: {
                            preset: 'snow',
                            background: {opacity: 0},
                            fullScreen: {zIndex: 1000},
                            particles: {
                                number: {value: 100, density: {enable: true, width: 1440, height: 900}},
                                paint: {fill: {color: {value: ['#AACCFF', '#88AADD']}}},
                                opacity: {value: {min: 0.7, max: 0.9}},
                                size: {value: {min: 2.5, max: 4}},
                                zIndex: {value: {min: 0, max: 60}, opacityRate: 0.75, sizeRate: 1, velocityRate: 1},
                            },
                        },
                    });
                }).then(function (container) {
                    blow(container);
                    return container;
                });
            },
        },
    };

    var fields = [
        ['position', 'x'], ['position', 'y'], ['position', 'z'], ['zIndexFactor'],
        ['size', 'value'], ['opacity', 'value'],
        ['velocity', 'x'], ['velocity', 'y'], ['retina', 'moveSpeed'],
        ['wobble', 'angle'], ['wobble', 'angleSpeed'], ['wobble', 'moveSpeed'],
    ];

    function owner(particle, field) {
        return field.slice(0, -1).reduce(function (object, name) {
            return object[name];
        }, particle);
    }

    function restore(container, key) {
        try {
            JSON.parse(sessionStorage.getItem(key) || '[]').forEach(function (saved, i) {
                var particle = container.particles.get(i);
                if (particle) {
                    fields.forEach(function (field, j) {
                        owner(particle, field)[field[field.length - 1]] = saved[j];
                    });
                }
            });
        } catch (e) {}
    }

    function save(container, key) {
        try {
            sessionStorage.setItem(key, JSON.stringify(container.particles.filter(function () {
                return true;
            }).map(function (particle) {
                return fields.map(function (field) {
                    return owner(particle, field)[field[field.length - 1]];
                });
            })));
        } catch (e) {}
    }

    function blow(container) {
        var wind = 0, target = 0, gust = 0, last = 0;
        function frame(time) {
            var seconds = last ? Math.min(time - last, 100) / 1000 : 0;
            last = time;
            if (time > gust) {
                target = (Math.random() * 2 - 1) * 40;
                gust = time + 4000 + Math.random() * 4000;
            }
            wind += (target - wind) * Math.min(seconds / 3, 1);
            if (container.animationStatus) {
                var shift = wind * seconds * container.retina.pixelRatio;
                for (var i = 0; i < container.particles.count; i++) {
                    var particle = container.particles.get(i);
                    particle.position.x += shift * (1 - particle.zIndexFactor);
                }
            }
            requestAnimationFrame(frame);
        }
        requestAnimationFrame(frame);
    }

    var current = document.currentScript;
    var name = current.dataset.effect;
    var effect = effects[name];
    if (!effect || window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        return;
    }
    var key = 'site-effect-' + name + '-' + fields.join(' ');
    var script = document.createElement('script');
    script.src = new URL(effect.script, current.src).href;
    script.onload = function () {
        effect.start().then(function (container) {
            restore(container, key);
            document.getElementById('site-effect').animate([{opacity: 0}, {opacity: 1}], 300);
            window.addEventListener('pagehide', function () {
                save(container, key);
            });
        });
    };
    document.head.appendChild(script);
})();
