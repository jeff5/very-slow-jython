"""
This module provides Python classes that can be used to describe
specialised Java classes needed by the AST generated from ASDL
and in the parser we generate with pegen.

Here we place specialised variants of the base types such as
`JavaPseudoEnum` used to create a JavaClass that behaves almost like a
Java-enum but that may extend a base class. We also specialise
memoized methods for our generated parser. This allows us to keep the
main javagen free of the application, and of a reasonable size.

You can find an example of use at the end of this file.  The primary
use case is probably to have one or several instances of `JavaClass`,
where you may add `JavaVariable`s as fields and `JavaMethod`s.
`JavaVariable`s are also used to represent parameters of methods.

Much of this code originated in Tobias Kohn's Java-pegen project. It
has been extensively adapted for use in Jython.
"""

from collections.abc import Iterable
from typing import Callable, Optional, TypeAlias

from .javagen import (JavaClass, JavaClassOrInterface, JavaField,
        JavaInterface, JavaMethod, JavaMemoizedMethod, JavaVariable,
        JAVA_PRIMITIVES, _PUBLIC, _PUBLIC_FINAL)


class JavaPseudoEnum(JavaClass):
    """
    This is not really an enum as we need the ability to have a specific base class.
    """

    def __init__(
            self,
            name: str,
            modifiers: Iterable[str] = (),
            base: str|JavaClass|None = None,
            **kwds
        ):
        # TODO Deal with visitable at ASDL level. (Not Java idea.)
        super().__init__(name, modifiers, base, visitable=False, **kwds)

        self.values: list[tuple[str, list]] = []

        self.add(JavaField('name', 'String', ('private', 'final')))
        self.add(JavaMethod(self, ('public',), 'String', 'toString', body='return this.name;'))
        self.add(JavaMethod(self, ('public',), self, 'valueOf', JavaVariable('s', 'String'), body=self._get_valueOf_method))

    def add(self, item):
        if isinstance(item, str):
            self.add_value(item, [])
        else:
            super().add(item)

    def add_value(self, value: str, args: Optional[list] = None):
        if args is None:
            args = []
        if isinstance(value, str) and value != '':
            for i, (n, a) in enumerate(self.values):
                if n == value:
                    self.values[i] = (value, args)
                    return
        self.values.append( (value, args) )

    def _get_valueOf_method(self) -> str:
        """
        Creates and returns the code body for the `valueOf`-method.
        """
        code = []
        for (value, _) in self.values:
            code.append(f"if (s.equals(\"{value}\"))\n      return {value};")
        code.append("throw new IllegalArgumentException(s);")
        return '    ' + '\n    '.join(code)

    def _get_values(self) -> str:
        """
        Creates the code for the value definitions that will be inserted into the class.
        """
        code = []
        for (value, args) in self.values:
            args = [f"\"{value}\""] + args
            code.append(f"  public static final {self.name} {value} = new {self.name}({', '.join(args)});")
        return '\n'.join(code)


class JavaVisitor(JavaClass):
    """
    Represents an actual visitor. Add the classes for which there
    should be a visit*() method by calls to add_visit_method().
    """
    def __init__(
            self,
            name: str,
            base:JavaClass = None,
            **kwds
    ):
        super().__init__(name, _PUBLIC, base, visitable=False, **kwds)

    def add_visit_method(self, item: JavaClass):
        """Add a method implementation corresponding to the class"""
        self.methods.append(
            JavaMethod(self, _PUBLIC, 'void', 'visit', JavaVariable('node', item),
                       body='// TODO visit fields of a ' + repr(item))
        )


class JavaVisitorInterface(JavaInterface):
    """
    Represents the interface visitors must implement. Add the classes
    for which there should be a visit*() method by calls to
    add_visit_method().
    """

    def add_visit_method(self, item: JavaClass):
        """Add a method implementation corresponding to the class"""
        self.methods.append(
            JavaMethod(self, _PUBLIC, 'void', 'visit', JavaVariable('node', item))
        )
        item.methods.append(
            JavaMethod(item, _PUBLIC, 'void', 'accept', JavaVariable('visitor', self),
                       body = 'visitor.visit(this);')
        )


class JavaMemoizedParserMethod(JavaMemoizedMethod):
    """
    This is a specialised version of the memoized method used for the parser, i.e. with a very specific
    memoization body.
    """

    def __init__(
            self,
            cls: 'JavaClass',
            name: str,
            java_return_type: str,
            args: Optional[JavaVariable|list[JavaVariable]] = None,
            body: Optional[str|list[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            is_non_empty_loop: bool = False,
            is_static: bool = False,
            is_public: bool = True,
            is_override: Optional[bool] = None
    ):
        super().__init__(cls, name, java_return_type, args, body, comment=comment,
                         hash_arg='m = this.mark()', hash_j_type='int',
                         is_static=is_static, is_public=is_public, is_override=is_override)
        self.is_non_empty_loop = is_non_empty_loop
        self.memo_class.add( JavaVariable('end_mark', 'int', is_exposed=True, is_final=True) )
        self.memo_class.add( JavaMethod(self.memo_class, ['public'], 'String', 'toString',
                                        body='if (item != null)\n      return item.toString() + ":~" + end_mark;\n'
                                             '    else\n      return "<null>:~" + end_mark;') )

    def get_memoization_body(self) -> str:
        """
        This method is responsible for generating the code that goes into the memoization part.
        """
        args = ', '.join([a.name for a in self.args])
        if self.hash_arg:
            hash_arg = self.hash_arg
            if '=' in hash_arg:
                hash_arg = hash_arg[:hash_arg.index('=')].strip()
        elif self.args:
            hash_arg = self.args[0].name
        else:
            raise ValueError("missing argument for memoization")
        get_arg = self._get_hash_arg_code()
        if get_arg: get_arg += '\n    '
        ret_type = JAVA_PRIMITIVES.get(self.java_return_type, self.java_return_type)
        code = f"    {get_arg}Memo<{ret_type}> info = {self.name}_cache.get({hash_arg});\n" \
               f"    if (info != null) {{\n" \
               f"      log(\"{self.name}() [cached]-> \" + info.toString());\n" \
               f"      this.reset(info.end_mark);\n" \
               f"      return info.item;\n" \
               f"    }}\n" \
               f"    logl(\"{self.name}() ...\");\n" \
               f"    this._level += 1;\n" \
               f"    {self.java_return_type} result = _{self.name}({args});\n" \
               f"    this._level -= 1;\n" \
               f"    log(\"{self.name}() [fresh]-> \", result);\n"
        # If the function returns a primitive type, we do not need to check whether the call was successful
        if ret_type != self.java_return_type:
            code += f"    {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
                    f"    return result;"
        elif self.is_non_empty_loop:
            code += \
                f"    if (result.length > 0) {{\n" \
                f"      {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
                f"      return result;" \
                f"    }}\n" \
                f"    return null;"
        else:
            code += \
               f"    if (result != null)\n" \
               f"      {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
               f"    return result;"
        return code



def main():

    def print_declaration(obj: JavaClassOrInterface):
            print(obj.declaration)
            print('-' * 50)

    # Here is a simple class with some fields and methods
    jc = JavaClass('Test', ()).extends(JavaClass('Ancestor'))
    jc.add(JavaField('caption', 'String', ('public', 'final')))
    jc.add(JavaField('posX', 'int')) # .is_optional = True
    jc.add(JavaField('posY', 'int')) # .is_optional = True
    jc.add(jm:=JavaMethod(jc, _PUBLIC, 'String', 'show'))
    jm.add('this.visible = true;')
    # jc.add(JavaMemoizedMethod(jc, 'eval', 'int', [JavaVariable('code', 'String')],
    #                           body='return Integer.parse(code);',
    #                           hash_arg='code', hash_j_type='String'))
    print_declaration(jc)

    # The interface is generated automatically from the class above
    iface = JavaInterface('TestI')
    iface.add_all(jc)
    print_declaration(iface)

    # Enums are fully reimplemented, allowing us the flexibility to have custom base classes
    en = JavaPseudoEnum('BinOp')
    en.add(['Add', 'Sub', 'Mul', 'Div'])
    print_declaration(en)


if __name__ == '__main__':
    main()
