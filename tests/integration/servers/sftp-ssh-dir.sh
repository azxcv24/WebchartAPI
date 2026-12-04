#!/bin/sh
# atmoz/sftp 시작 스크립트: 테스트가 SFTP로 authorized_keys를 올릴 수 있게 ~/.ssh를 만든다.
# 홈(/home/test)은 chroot라 root 소유여야 해서 사용자가 직접 만들 수 없다.
set -eu
mkdir -p /home/test/.ssh
chown test /home/test/.ssh
chmod 700 /home/test/.ssh
