#include <stdio.h>
/* 跨行块注释
   第二行也是注释 */
int main(void) {
    const char *text = "// 字符串中的斜杠";
    printf("%s", text); // 混合行
    return 0;
}
