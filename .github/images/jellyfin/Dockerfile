FROM lscr.io/linuxserver/jellyfin:{VERSION} AS base-fonts
RUN apt-get update && \
    apt-get install -y --no-install-recommends fontconfig fonts-noto-cjk && \
    rm -rf /var/lib/apt/lists/*

FROM base-fonts AS extra-fonts
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk-extra

FROM base-fonts
# Copy the extra weights in separate layers so a failed upload repeats a smaller blob.
COPY --from=extra-fonts /usr/share/fonts/opentype/noto/NotoSansCJK-Thin.ttc \
    /usr/share/fonts/opentype/noto/NotoSansCJK-Light.ttc /usr/share/fonts/opentype/noto/
COPY --from=extra-fonts /usr/share/fonts/opentype/noto/NotoSansCJK-DemiLight.ttc \
    /usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc \
    /usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc /usr/share/fonts/opentype/noto/
COPY --from=extra-fonts /usr/share/fonts/opentype/noto/NotoSerifCJK-ExtraLight.ttc \
    /usr/share/fonts/opentype/noto/NotoSerifCJK-Light.ttc /usr/share/fonts/opentype/noto/
COPY --from=extra-fonts /usr/share/fonts/opentype/noto/NotoSerifCJK-Medium.ttc \
    /usr/share/fonts/opentype/noto/NotoSerifCJK-SemiBold.ttc /usr/share/fonts/opentype/noto/
COPY --from=extra-fonts /usr/share/fonts/opentype/noto/NotoSerifCJK-Black.ttc /usr/share/fonts/opentype/noto/
COPY --from=extra-fonts /usr/share/doc/fonts-noto-cjk-extra/copyright /usr/share/doc/fonts-noto-cjk-extra/copyright

ARG YT_DLP_VERSION=2026.12.06
RUN curl --fail --show-error --silent --location --retry 3 \
      "https://github.com/yt-dlp/yt-dlp/releases/download/${YT_DLP_VERSION}/yt-dlp_linux" \
      --output /tmp/yt-dlp && \
    echo "babeaad74de6d6457ea026b3934fff8de57e0d65a353d93895957af07c427046  /tmp/yt-dlp" | sha256sum --check && \
    install -m 0755 /tmp/yt-dlp /usr/bin/yt-dlp && \
    test "$(yt-dlp --version)" = "$YT_DLP_VERSION" && \
    fc-cache -f && \
    test -n "$(fc-list -f '%{file}' ':family=Noto Sans CJK SC:charset=7535')" && \
    rm -f /tmp/yt-dlp
